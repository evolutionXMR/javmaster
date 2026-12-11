import asyncio
import errno
import inspect
import sys
import unittest
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import jav_scraper  # noqa: E402

JAVBUS = "https://www.javbus.com"

JAVBUS_DETAIL = """<html><head><title>IPX-123 美人OLの誘惑 - JavBus</title></head><body>
<div class="container">
<h3>IPX-123 美人OLの誘惑</h3>
<div class="row movie">
 <div class="col-md-9 screencap"><a class="bigImage" href="/pics/cover/7kpb_b.jpg"><img src="/pics/cover/7kpb_b.jpg" title="IPX-123"></a></div>
 <div class="col-md-3 info">
  <p><span class="header">識別碼:</span> <span style="color:#CC0000;">IPX-123</span></p>
  <p><span class="header">發行日期:</span> 2018-05-01</p>
  <p><span class="header">長度:</span> 120分鐘</p>
  <p><span class="header">製作商:</span> <a href="https://www.javbus.com/studio/80">アイデアポケット</a></p>
  <p class="header">類別:</p>
  <p><span class="genre"><label><input type="checkbox" value="e" name="gr_sel"><a href="https://www.javbus.com/genre/e">巨乳</a></label></span>
     <span class="genre"><label><input type="checkbox" value="4" name="gr_sel"><a href="https://www.javbus.com/genre/4">單體作品</a></label></span></p>
  <p class="star-show"><span class="header" style="cursor: pointer;">演員</span>:</p>
  <p><span class="genre" onmouseover="hoverdiv(event,'star_okq')" onmouseout="hoverdiv(event,'star_okq')"><a href="https://www.javbus.com/star/okq">桃乃木かな</a></span>
     <span class="genre" onmouseover="hoverdiv(event,'star_x1')" onmouseout="hoverdiv(event,'star_x1')"><a href="https://www.javbus.com/star/x1">相沢みなみ</a></span></p>
 </div>
</div></div></body></html>"""

JAVBUS_DETAIL_1234 = JAVBUS_DETAIL.replace("IPX-123", "IPX-1234")
AGE_PAGE = "<html><head><title>Age Verification - JavBus</title></head><body><div class='movie'>IPX-123</div></body></html>"
CF_PAGE = ("<html><head><title>Just a moment...</title></head><body>IPX-123 movie"
           "<script>window._cf_chl_opt={cvId:'3'};</script><div id='cf-chl-widget-x'></div></body></html>")
FANZA_AGE_PAGE = "<html><head><title>年齢認証 - FANZA</title></head><body><h1>年齢認証</h1>ipx00123</body></html>"
JAVBUS_SEARCH = """<div id="waterfall">
<a class="movie-box" href="https://www.javbus.com/SIPX-1234"><div class="photo-info"><span>別作品<br><date>SIPX-1234</date> / <date>2020-01-01</date></span></div></a>
<a class="movie-box" href="https://www.javbus.com/IPX-1234"><div class="photo-info"><span>別作品2<br><date>IPX-1234</date> / <date>2020-01-02</date></span></div></a>
<a class="movie-box" href="https://www.javbus.com/IPX-123"><div class="photo-info"><span>美人OL<br><date>IPX-123</date> / <date>2018-05-01</date></span></div></a>
</div>"""


def run(coro):
    return asyncio.run(coro)


def fake_fetcher(pages, fetched):
    async def _fetch_text(session, url, headers=None):
        fetched.append(url)
        return pages.get(url, ("not found", 404))
    return _fetch_text


def good_meta(code, **extra):
    data = {"code": code, "title": "作品名", "url": f"https://example.test/{code}", "cover": "",
            "actors": ["女優A"], "genres": [], "page_code": code, "source": "fake"}
    data.update(extra)
    return data


class CodeParsingTests(unittest.TestCase):
    def test_chinese_subtitle_suffix_variants(self):
        for name in ("IPX-123-C.mp4", "ipx-123_ch.mkv", "IPX-123ch.mp4", "[FHD] IPX-123-C.mp4",
                     "IPX-123_C.mp4", "IPX-123-CH.mp4", "hhd800.com@IPX-123-C.mp4"):
            with self.subTest(name=name):
                info = jav_scraper.extract_movie_code_info(name)
                self.assertEqual(info["code"], "IPX-123")
                self.assertEqual(info["local_code"], "IPX-123-C")
                self.assertTrue(info["has_chinese_subtitle"])

    def test_non_subtitle_suffixes(self):
        for name in ("IPX-123.mp4", "IPX-123-CD1.mp4", "IPX-123-Cute.mp4", "IPX-123-CHINESE.mp4", "IPX-123_cd2.mkv"):
            with self.subTest(name=name):
                info = jav_scraper.extract_movie_code_info(name)
                self.assertEqual(info["code"], "IPX-123")
                self.assertFalse(info["has_chinese_subtitle"])
                self.assertEqual(info["local_code"], "IPX-123")

    def test_prefix_is_not_split_from_longer_code(self):
        self.assertEqual(jav_scraper.extract_movie_code("SIPX-1234.mp4"), "SIPX-1234")

    def test_fc2_variants_canonical(self):
        for name in ("FC2-PPV-1234567.mp4", "FC2PPV 1234567.mp4", "fc2-ppv_1234567.mp4", "FC2PPV-1234567.mkv", "FC2-1234567.mp4"):
            with self.subTest(name=name):
                self.assertEqual(jav_scraper.extract_movie_code(name), "FC2-PPV-1234567")

    def test_exact_normalized_code_match(self):
        self.assertTrue(jav_scraper._codes_match("IPX-0123", "IPX-123"))
        self.assertTrue(jav_scraper._codes_match("ipx123", "IPX-123"))
        self.assertTrue(jav_scraper._codes_match("FC2PPV 1234567", "FC2-PPV-1234567"))
        self.assertFalse(jav_scraper._codes_match("SIPX-1234", "IPX-123"))
        self.assertFalse(jav_scraper._codes_match("IPX-1234", "IPX-123"))
        self.assertFalse(jav_scraper._codes_match("", "IPX-123"))

    def test_text_mentions_code_is_token_exact(self):
        self.assertTrue(jav_scraper._text_mentions_code("[IPX-123] 作品", "IPX-123"))
        self.assertTrue(jav_scraper._text_mentions_code("ipx00123", "IPX-123"))
        self.assertFalse(jav_scraper._text_mentions_code("SIPX-1234 作品", "IPX-123"))
        self.assertFalse(jav_scraper._text_mentions_code("IPX-1234 作品", "IPX-123"))
        self.assertFalse(jav_scraper._text_mentions_code("SIPX-123 作品", "IPX-123"))


class JavBusParsingTests(unittest.TestCase):
    def test_genres_exclude_star_links_and_actors_come_from_star_spans(self):
        meta = jav_scraper.parse_javbus_detail(JAVBUS_DETAIL, "IPX-123", f"{JAVBUS}/IPX-123")
        self.assertEqual(meta["genres"], ["巨乳", "單體作品"])
        self.assertEqual(meta["actors"], ["桃乃木かな", "相沢みなみ"])
        self.assertEqual(meta["page_code"], "IPX-123")
        self.assertEqual(meta["title"], "美人OLの誘惑")

    def test_star_name_divs_still_preferred_for_actors(self):
        page = JAVBUS_DETAIL.replace("</body>", '<div class="star-name"><a href="/star/okq">桃乃木かな</a></div></body>')
        meta = jav_scraper.parse_javbus_detail(page, "IPX-123", f"{JAVBUS}/IPX-123")
        self.assertEqual(meta["actors"], ["桃乃木かな"])
        self.assertNotIn("桃乃木かな", meta["genres"])


class BlockAndValidatorTests(unittest.TestCase):
    def test_block_pages_detected(self):
        for page in (AGE_PAGE, CF_PAGE, FANZA_AGE_PAGE,
                     "<html><title>FANZA</title><body>このサービスはお住まいの地域からご利用になれません</body></html>"):
            with self.subTest(page=page[:40]):
                self.assertTrue(jav_scraper._is_blocked_page(page))
        self.assertFalse(jav_scraper._is_blocked_page(JAVBUS_DETAIL))

    def test_validator_rejects_bad_metadata(self):
        bad = [
            good_meta("IPX-123", title=""),
            good_meta("IPX-123", title="IPX-123"),
            good_meta("IPX-123", title="年齢認証"),
            good_meta("IPX-123", title="Just a moment..."),
            good_meta("IPX-123", page_code="IPX-1234"),
            good_meta("IPX-123", page_code="SIPX-1234"),
            good_meta("IPX-123", page_code=""),
        ]
        for meta in bad:
            with self.subTest(meta=meta):
                with self.assertRaises(ValueError):
                    jav_scraper.validate_metadata(meta, "IPX-123")
        self.assertIs(jav_scraper.validate_metadata(good_meta("IPX-123", page_code="IPX-0123"), "IPX-123")["source"], "fake")


class JavBusFetchTests(unittest.TestCase):
    def fetch(self, pages):
        fetched = []
        with patch.object(jav_scraper, "JAVBUS_BASE_URL", JAVBUS), \
                patch.object(jav_scraper, "_fetch_text", fake_fetcher(pages, fetched)):
            try:
                return run(jav_scraper._fetch_javbus_metadata(None, "IPX-123")), fetched
            except ValueError as exc:
                return exc, fetched

    def test_real_detail_page_accepted(self):
        meta, fetched = self.fetch({f"{JAVBUS}/IPX-123": (JAVBUS_DETAIL, 200)})
        self.assertEqual(meta["title"], "美人OLの誘惑")
        self.assertEqual(fetched, [f"{JAVBUS}/IPX-123"])

    def test_age_or_challenge_page_falls_through_to_exact_search_hit(self):
        search = f"{JAVBUS}/search/IPX-123&type=1"
        for blocked in (AGE_PAGE, CF_PAGE, JAVBUS_DETAIL_1234):
            with self.subTest(blocked=blocked[:30]):
                pages = {
                    f"{JAVBUS}/IPX-123": (blocked, 200),
                    search: (JAVBUS_SEARCH, 200),
                    f"{JAVBUS}/SIPX-1234": (JAVBUS_DETAIL.replace("IPX-123", "SIPX-1234"), 200),
                    f"{JAVBUS}/IPX-1234": (JAVBUS_DETAIL_1234, 200),
                }
                # Search hit for IPX-123 points at the same URL; serve the real page second time.
                calls = {"n": 0}
                orig = pages[f"{JAVBUS}/IPX-123"]

                async def _fetch_text(session, url, headers=None, _pages=pages, _orig=orig):
                    fetched.append(url)
                    if url == f"{JAVBUS}/IPX-123":
                        calls["n"] += 1
                        return _orig if calls["n"] == 1 else (JAVBUS_DETAIL, 200)
                    return _pages.get(url, ("not found", 404))

                fetched = []
                with patch.object(jav_scraper, "JAVBUS_BASE_URL", JAVBUS), \
                        patch.object(jav_scraper, "_fetch_text", _fetch_text):
                    meta = run(jav_scraper._fetch_javbus_metadata(None, "IPX-123"))
                self.assertEqual(meta["page_code"], "IPX-123")
                self.assertEqual(meta["title"], "美人OLの誘惑")
                self.assertNotIn(f"{JAVBUS}/SIPX-1234", fetched)
                self.assertNotIn(f"{JAVBUS}/IPX-1234", fetched)

    def test_only_similar_codes_in_search_raises(self):
        search = f"{JAVBUS}/search/IPX-123&type=1"
        result, fetched = self.fetch({
            f"{JAVBUS}/IPX-123": (AGE_PAGE, 200),
            search: (JAVBUS_SEARCH.replace('href="https://www.javbus.com/IPX-123"><div class="photo-info"><span>美人OL<br><date>IPX-123</date>', 'href="https://www.javbus.com/X"><div><span>x<br><date>IPX-12345</date>'), 200),
        })
        self.assertIsInstance(result, ValueError)
        self.assertEqual(fetched, [f"{JAVBUS}/IPX-123", search])


class JavDBFetchTests(unittest.TestCase):
    def test_search_card_match_is_exact(self):
        base = "https://javdb.test"
        detail = """<html><head><title>IPX-123 美人OL | JavDB</title></head><body>
<h2 class="title is-4"><strong>IPX-123 </strong><strong class="current-title">美人OL</strong></h2>
<div class="panel-block first-block"><strong>番號:</strong>&nbsp;<span class="value"><a href="/video_codes/IPX">IPX</a>-123</span></div>
</body></html>"""
        search = """<div class="movie-list">
<a href="/v/aaa" class="box" title="x"><div class="video-title"><strong>SIPX-1234</strong> x</div></a>
<a href="/v/ccc" class="box" title="y"><div class="video-title"><strong>IPX-1234</strong> y</div></a>
<a href="/v/bbb" class="box" title="美人OL"><div class="video-title"><strong>IPX-123</strong> 美人OL</div></a>
</div>"""
        fetched = []
        pages = {f"{base}/search?q=IPX-123&f=all": (search, 200), f"{base}/v/bbb": (detail, 200),
                 f"{base}/v/aaa": (detail.replace("IPX-123", "SIPX-1234").replace(">IPX<", ">SIPX<"), 200)}
        with patch.object(jav_scraper, "JAVDB_BASE_URL", base), \
                patch.object(jav_scraper, "_fetch_text", fake_fetcher(pages, fetched)):
            meta = run(jav_scraper._fetch_javdb_metadata(None, "IPX-123"))
        self.assertEqual(meta["page_code"], "IPX-123")
        self.assertEqual(meta["title"], "美人OL")
        self.assertNotIn(f"{base}/v/aaa", fetched)
        self.assertNotIn(f"{base}/v/ccc", fetched)


class _DummySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FetchMetadataTests(unittest.TestCase):
    def run_sources(self, fetchers):
        with patch.object(jav_scraper, "_HAS_CURL_CFFI", False), \
                patch.object(jav_scraper.aiohttp, "ClientSession", _DummySession), \
                patch.dict(jav_scraper.FETCHERS, fetchers, clear=True), \
                patch.object(jav_scraper, "metadata_source_order", lambda: list(fetchers)):
            return run(jav_scraper.fetch_metadata("ipx-123"))

    def test_invalid_results_fall_through_to_next_source(self):
        async def blocked(session, code):
            return good_meta(code, title="年齢認証", source="fanza")

        async def wrong_code(session, code):
            return good_meta(code, page_code="IPX-1234", source="javdb")

        async def good(session, code):
            return good_meta(code, source="javbus")

        meta = self.run_sources({"fanza": blocked, "javdb": wrong_code, "javbus": good})
        self.assertEqual(meta["source"], "javbus")

    def test_all_invalid_raises_with_each_reason(self):
        async def blocked(session, code):
            return good_meta(code, title="Just a moment...", source="javdb")

        async def missing(session, code):
            raise ValueError("JavBus 未找到")

        with self.assertRaises(ValueError) as ctx:
            self.run_sources({"javdb": blocked, "javbus": missing})
        self.assertIn("javdb:", str(ctx.exception))
        self.assertIn("javbus: JavBus 未找到", str(ctx.exception))


class NfoAndNameTests(unittest.TestCase):
    def test_nfo_escapes_and_strips_xml_invalid_control_chars(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "IPX-123.nfo"
            meta = good_meta("IPX-123", title='A\x01B <&> "q"\x0b', actors=["名\x08前"], genres=["g\x1f1"])
            meta["local_code"] = "IPX-123"
            jav_scraper.write_nfo(path, meta, "IPX-123.mp4")
            root = ET.parse(path).getroot()
            self.assertEqual(root.findtext("originaltitle"), 'AB <&> "q"')
            self.assertEqual(root.findtext("actor/name"), "名前")
            self.assertEqual(root.findtext("genre"), "g1")
            self.assertIn(b"&lt;&amp;&gt;", path.read_bytes())

    def test_safe_name_strips_reserved_and_caps_bytes(self):
        self.assertEqual(jav_scraper._safe_name('a/b\\c:d*e?f"g<h>i|j\x01k. . '), "abcdefghijk")
        self.assertEqual(jav_scraper._safe_name("..", "fallback"), "fallback")
        long_name = "美" * 100
        capped = jav_scraper._safe_name(long_name)
        self.assertLessEqual(len(capped.encode("utf-8")), 120)
        self.assertEqual(capped, "美" * 40)
        self.assertEqual(jav_scraper._actor_folder_name(["A/B", "C:D"]), "AB,CD")


class ScrapeMovieSafetyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.src_dir = self.tmp / "src"
        self.src_dir.mkdir()
        self.out = self.tmp / "out"
        self.stack = ExitStack()
        self.meta_overrides = {}

        async def fake_fetch_metadata(code):
            return good_meta(code, cover="https://example.test/cover.jpg", **self.meta_overrides)

        self.downloads = []

        async def fake_download_file(url, dest):
            self.downloads.append(dest)
            dest.write_bytes(b"jpg")
            return True

        self.stack.enter_context(patch.object(jav_scraper, "fetch_metadata", fake_fetch_metadata))
        self.download_patch = self.stack.enter_context(patch.object(jav_scraper, "_download_file", fake_download_file))

    def tearDown(self):
        self.stack.close()
        self._tmp.cleanup()

    def make(self, name, data=b"video"):
        path = self.src_dir / name
        path.write_bytes(data)
        return path

    def test_video_moved_last_and_result_has_absolute_paths(self):
        source = self.make("IPX-123ch.mp4")
        sub = self.make("IPX-123ch.chs.srt", b"sub")
        seen = {}

        async def download(url, dest):
            seen["source_present"] = source.exists()
            seen["nfo_present"] = (dest.parent / "IPX-123-C.nfo").exists()
            dest.write_bytes(b"jpg")
            return True

        with patch.object(jav_scraper, "_download_file", download):
            result = run(jav_scraper.scrape_movie(source, self.out))
        self.assertTrue(seen["source_present"])
        self.assertTrue(seen["nfo_present"])
        dest_dir = self.out / "女優A" / "IPX-123"
        self.assertEqual(Path(result["video_path"]), dest_dir / "IPX-123-C.mp4")
        self.assertEqual(Path(result["nfo_path"]), dest_dir / "IPX-123-C.nfo")
        for key in ("video_path", "nfo_path"):
            self.assertTrue(Path(result[key]).is_absolute())
            self.assertTrue(Path(result[key]).is_file())
        self.assertEqual(result["video"], result["video_path"])
        self.assertEqual(result["nfo"], result["nfo_path"])
        self.assertEqual((dest_dir / "IPX-123-C.chs.srt").read_bytes(), b"sub")
        self.assertEqual(result["subtitles"], [str(dest_dir / "IPX-123-C.chs.srt")])
        self.assertFalse(source.exists())
        self.assertFalse(sub.exists())
        root = ET.parse(dest_dir / "IPX-123-C.nfo").getroot()
        self.assertIn("中文字幕", [e.text for e in root.findall("genre")])

    def test_failure_before_move_rolls_back_and_keeps_source(self):
        source = self.make("IPX-123.mp4")
        sub = self.make("IPX-123.srt", b"sub")

        async def broken_download(url, dest):
            dest.write_bytes(b"partial")
            raise RuntimeError("network down")

        with patch.object(jav_scraper, "_download_file", broken_download):
            with self.assertRaises(RuntimeError):
                run(jav_scraper.scrape_movie(source, self.out))
        self.assertEqual(source.read_bytes(), b"video")
        self.assertEqual(sub.read_bytes(), b"sub")
        self.assertFalse(self.out.exists())

    def test_video_move_failure_restores_subtitles_and_removes_metadata(self):
        source = self.make("IPX-123.mp4")
        sub = self.make("IPX-123.ass", b"sub")
        self.out.mkdir()
        real_move = jav_scraper._move_no_clobber

        def flaky_move(src, dst):
            if Path(src) == source:
                raise OSError("disk full")
            return real_move(src, dst)

        with patch.object(jav_scraper, "_move_no_clobber", flaky_move):
            with self.assertRaises(OSError):
                run(jav_scraper.scrape_movie(source, self.out))
        self.assertEqual(source.read_bytes(), b"video")
        self.assertEqual(sub.read_bytes(), b"sub")
        self.assertTrue(self.out.is_dir())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_existing_destination_video_is_never_overwritten(self):
        source = self.make("IPX-123.mp4")
        dest_dir = self.out / "女優A" / "IPX-123"
        dest_dir.mkdir(parents=True)
        (dest_dir / "IPX-123.mp4").write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            run(jav_scraper.scrape_movie(source, self.out))
        self.assertEqual(source.read_bytes(), b"video")
        self.assertEqual((dest_dir / "IPX-123.mp4").read_bytes(), b"old")
        self.assertFalse((dest_dir / "IPX-123.nfo").exists())
        self.assertEqual(self.downloads, [])

    def test_blocked_metadata_is_rejected_before_touching_files(self):
        self.meta_overrides = {"title": "年齢認証"}
        source = self.make("IPX-123.mp4")
        with self.assertRaises(ValueError):
            run(jav_scraper.scrape_movie(source, self.out))
        self.assertTrue(source.exists())
        self.assertFalse(self.out.exists())

    def test_only_video_in_folder_takes_unrelated_subtitles(self):
        # Ownerless subtitles are only claimed from the task's exact member
        # list (single-video task); a manual call without members takes none.
        source = self.make("ipx-123_ch.mkv")
        members = [source, self.make("random name.eng.ass", b"a"), self.make("other.srt", b"b"),
                   self.make("notes.txt", b"c")]
        result = run(jav_scraper.scrape_movie(source, self.out, members=[str(p) for p in members]))
        dest_dir = self.out / "女優A" / "IPX-123"
        self.assertEqual((dest_dir / "IPX-123-C.eng.ass").read_bytes(), b"a")
        self.assertEqual((dest_dir / "IPX-123-C.srt").read_bytes(), b"b")
        self.assertTrue((self.src_dir / "notes.txt").exists())
        self.assertEqual(len(result["subtitles"]), 2)

    def test_multi_video_folder_only_moves_matching_subtitles(self):
        source = self.make("IPX-123.mp4")
        self.make("IPX-123-trailer.mp4", b"t")
        self.make("IPX-456.mp4", b"x")
        self.make("IPX-123.zh.srt", b"mine")
        self.make("IPX-123-trailer.srt", b"trailer")
        self.make("IPX-456.srt", b"other")
        self.make("unrelated.srt", b"u")
        result = run(jav_scraper.scrape_movie(source, self.out))
        dest_dir = self.out / "女優A" / "IPX-123"
        self.assertEqual(result["subtitles"], [str(dest_dir / "IPX-123.zh.srt")])
        for name in ("IPX-123-trailer.srt", "IPX-456.srt", "unrelated.srt"):
            self.assertTrue((self.src_dir / name).exists(), name)


class MoveNoClobberTests(unittest.TestCase):
    def test_refuses_existing_destination(self):
        with TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "a.mp4", Path(tmp) / "b.mp4"
            src.write_bytes(b"new")
            dst.write_bytes(b"old")
            with self.assertRaises(FileExistsError):
                jav_scraper._move_no_clobber(src, dst)
            self.assertEqual(src.read_bytes(), b"new")
            self.assertEqual(dst.read_bytes(), b"old")

    def test_cross_device_fallback(self):
        with TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "a.mp4", Path(tmp) / "b.mp4"
            src.write_bytes(b"new")
            with patch.object(jav_scraper.os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
                jav_scraper._move_no_clobber(src, dst)
            self.assertFalse(src.exists())
            self.assertEqual(dst.read_bytes(), b"new")

    def test_scrape_uses_to_thread_for_blocking_moves(self):
        body = inspect.getsource(jav_scraper.scrape_movie)
        self.assertIn("asyncio.to_thread(_move_no_clobber, src, dst)", body)
        self.assertNotIn("shutil.move(", body)


class _MonkeyPatch:
    def __init__(self, stack):
        self.stack = stack

    def setattr(self, target, name, value):
        self.stack.enter_context(patch.object(target, name, value))


class PytestStyleScraperTests(unittest.TestCase):
    """Run the pytest-style functions in test_jav_scraper.py under unittest too."""

    def test_legacy_functions(self):
        import test_jav_scraper as legacy
        funcs = [getattr(legacy, n) for n in dir(legacy) if n.startswith("test_") and callable(getattr(legacy, n))]
        self.assertTrue(funcs)
        for func in funcs:
            with self.subTest(func=func.__name__), TemporaryDirectory() as tmp, ExitStack() as stack:
                params = inspect.signature(func).parameters
                kwargs = {}
                if "tmp_path" in params:
                    kwargs["tmp_path"] = Path(tmp)
                if "monkeypatch" in params:
                    kwargs["monkeypatch"] = _MonkeyPatch(stack)
                func(**kwargs)


if __name__ == "__main__":
    unittest.main()

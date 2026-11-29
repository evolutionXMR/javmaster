"""JavLibrary parsing (real saved pages) and the FlareSolverr/clearance fetch path."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import jav_scraper as js

FIX = Path(__file__).parent / "fixtures" / "javlibrary"
BASE = "https://www.javlibrary.com"
CHALLENGE = "<html><head><title>Just a moment...</title></head><body><script src='/cdn-cgi/challenge-platform/x'></script></body></html>"


def page(name):
    return (FIX / name).read_text(encoding="utf-8")


class JavLibraryParserTests(unittest.TestCase):
    def test_detail_fields(self):
        meta = js.validate_metadata(js.parse_javlibrary_detail(page("detail_SONE-573.html"), "SONE-573", f"{BASE}/cn/javmey3g44.html"), "SONE-573")
        self.assertEqual(meta["title"], "糞下品な女教師なんだからボクに犯●れて当然って、分かるよね？")
        self.assertEqual(meta["date"], "2025-06-24")
        self.assertEqual(meta["runtime"], "120")
        self.assertEqual(meta["director"], "昇天シロー")
        self.assertEqual(meta["studio"], "S1 NO.1 STYLE")
        self.assertEqual(meta["publisher"], "S1 NO.1 STYLE")
        self.assertEqual(meta["actors"], ["七ツ森りり"])
        self.assertIn("女教师", meta["genres"])
        self.assertNotIn("七ツ森りり", meta["genres"])
        self.assertEqual(meta["cover"], "https://pics.dmm.co.jp/mono/movie/adult/sone573/sone573pl.jpg")
        self.assertEqual(meta["source"], "javlibrary")

    def test_search_prefers_exact_code_and_regular_edition(self):
        urls = js.parse_javlibrary_search(page("search_SSIS-001.html"), "SSIS-001", f"{BASE}/cn/vl_searchbyid.php?keyword=SSIS-001")
        self.assertEqual(urls[0], f"{BASE}/cn/javmezzbqu.html")      # DVD edition, not Blu-ray
        self.assertEqual(urls[1], f"{BASE}/cn/javmezzbqq.html")      # Blu-ray second
        self.assertEqual(len(urls), 2)                                # SSIS-010 etc. excluded

    def test_wrong_code_detail_rejected(self):
        with self.assertRaises(ValueError):
            js.validate_metadata(js.parse_javlibrary_detail(page("detail_SONE-573.html"), "SONE-575", BASE), "SONE-575")


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []


class FetchPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.file = os.path.join(self.tmp.name, "cf_clearance.json")
        self.patches = [patch.object(js, "CF_CLEARANCE_FILE", self.file), patch.object(js, "_cf_clearance_cache", None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_fetch(self, raw_responses, solved=None, fs_url="http://fs:8191/v1"):
        sent = []

        async def raw(session, url, hdrs):
            sent.append(dict(hdrs))
            return raw_responses.pop(0)

        async def fs_get(url, hdrs):
            store = js._load_clearances()
            store[js._clearance_key(url)] = {"cookies": {"cf_clearance": "abc"}, "user_agent": "UA-152", "solved_at": 1, "expires": 9e12}
            js._save_clearances(store)
            return solved

        with patch.object(js, "FLARESOLVERR_URL", fs_url), patch.object(js, "_raw_fetch", raw), patch.object(js, "_flaresolverr_get", fs_get):
            result = asyncio.run(js._fetch_text(None, f"{BASE}/cn/vl_searchbyid.php?keyword=SONE-573"))
        return result, sent

    def test_challenge_is_solved_then_clearance_reused(self):
        result, sent = self.run_fetch([(CHALLENGE, 403)], solved=(page("detail_SONE-573.html"), 200))
        self.assertEqual(result[1], 200)
        self.assertIn("video_title", result[0])
        self.assertNotIn("cf_clearance", sent[0].get("Cookie", ""))
        # next request uses the stored cookie + matching user agent
        _, sent2 = self.run_fetch([("<html>ok</html>", 200)])
        self.assertIn("cf_clearance=abc", sent2[0]["Cookie"])
        self.assertIn("age=verified", sent2[0]["Cookie"])          # existing cookies kept
        self.assertEqual(sent2[0]["User-Agent"], "UA-152")
        self.assertTrue(json.load(open(self.file))["javlibrary.com"]["cookies"]["cf_clearance"])

    def test_without_flaresolverr_challenge_is_returned_as_is(self):
        result, _ = self.run_fetch([(CHALLENGE, 403)], fs_url="")
        self.assertEqual(result[1], 403)

    def test_fetcher_reports_missing_flaresolverr(self):
        async def fake_fetch(session, url, headers=None):
            return CHALLENGE, 403
        with patch.object(js, "_fetch_text", fake_fetch), patch.object(js, "FLARESOLVERR_URL", ""):
            with self.assertRaisesRegex(ValueError, "FLARESOLVERR_URL"):
                asyncio.run(js._fetch_javlibrary_metadata(None, "SONE-573"))

    def test_fetcher_follows_search_list_ja_actors_cn_genres(self):
        ja_detail = page("detail_SONE-573.html").replace("SONE-573", "SSIS-001").replace("七ツ森りり", "葵つかさ").replace("女教师", "女教師")
        cn_detail = page("detail_SONE-573.html").replace("SONE-573", "SSIS-001").replace("七ツ森りり", "葵司")
        pages = {
            f"{BASE}/ja/vl_searchbyid.php?keyword=SSIS-001": (page("search_SSIS-001.html"), 200),
            f"{BASE}/ja/javmezzbqu.html": (ja_detail, 200),
            f"{BASE}/cn/javmezzbqu.html": (cn_detail, 200),
        }
        seen = []

        async def fake_fetch(session, url, headers=None):
            seen.append(url)
            return pages[url]
        with patch.object(js, "_fetch_text", fake_fetch):
            meta = asyncio.run(js._fetch_javlibrary_metadata(None, "SSIS-001"))
        self.assertEqual(seen, [f"{BASE}/ja/vl_searchbyid.php?keyword=SSIS-001", f"{BASE}/ja/javmezzbqu.html", f"{BASE}/cn/javmezzbqu.html"])
        self.assertEqual(meta["page_code"], "SSIS-001")
        self.assertEqual(meta["actors"], ["葵つかさ"])          # Japanese name kept
        self.assertIn("女教师", meta["genres"])                  # Chinese genres
        self.assertEqual(meta["url"], f"{BASE}/cn/javmezzbqu.html")

    def test_direct_hit_uses_canonical_detail_url(self):
        detail = page("detail_SONE-573.html")
        pages = {
            f"{BASE}/ja/vl_searchbyid.php?keyword=SONE-573": (detail, 200),
            f"{BASE}/cn/javmey3g44.html": (detail, 200),
        }

        async def fake_fetch(session, url, headers=None):
            return pages[url]
        with patch.object(js, "_fetch_text", fake_fetch):
            meta = asyncio.run(js._fetch_javlibrary_metadata(None, "SONE-573"))
        self.assertEqual(meta["url"], f"{BASE}/cn/javmey3g44.html")

    def test_no_result_page(self):
        async def fake_fetch(session, url, headers=None):
            return page("search_none.html"), 200
        with patch.object(js, "_fetch_text", fake_fetch):
            with self.assertRaisesRegex(ValueError, "搜索无结果"):
                asyncio.run(js._fetch_javlibrary_metadata(None, "ZZZQ-999"))


class PacingTests(unittest.TestCase):
    def test_javlibrary_requests_are_spaced_and_429_retried(self):
        responses = [("denied", 429), ("<html>ok</html>", 200), ("<html>ok</html>", 200)]

        async def http_get(session, url, hdrs):
            return responses.pop(0)

        sleeps = []
        real_sleep = asyncio.sleep

        async def fake_sleep(sec):
            sleeps.append(round(sec, 1))
            await real_sleep(0)

        async def go():
            a = await js._raw_fetch(None, f"{BASE}/ja/x", {})
            b = await js._raw_fetch(None, f"{BASE}/ja/y", {})
            return a, b

        with patch.object(js, "_http_get", http_get), patch.object(js.asyncio, "sleep", fake_sleep), \
                patch.dict(js._host_last, {}, clear=True), patch.dict(js._host_locks, {}, clear=True), \
                patch.dict(js.HOST_MIN_INTERVAL, {"javlibrary.com": 2.5}):
            a, b = asyncio.run(go())
        self.assertEqual(a[1], 200)                 # 429 retried
        self.assertEqual(b[1], 200)
        self.assertIn(15, sleeps)                   # backoff after 429
        self.assertTrue(any(2.0 <= x <= 2.5 for x in sleeps), sleeps)   # pacing between requests

    def test_other_hosts_not_paced(self):
        async def http_get(session, url, hdrs):
            return "ok", 200
        with patch.object(js, "_http_get", http_get), patch.object(js.asyncio, "sleep", AsyncMock()) as sl:
            asyncio.run(js._raw_fetch(None, "https://javdb.com/x", {}))
        sl.assert_not_called()


if __name__ == "__main__":
    unittest.main()

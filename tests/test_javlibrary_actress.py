"""JavLibrary actress (star) monitoring: parsing, star-id resolution, merge priority."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import jav_scraper as js

FIX = Path(__file__).parent / "fixtures" / "javlibrary"
BASE = "https://www.javlibrary.com"


def page(name):
    return (FIX / name).read_text(encoding="utf-8")


class StarParsingTests(unittest.TestCase):
    def test_text_list_has_codes_dates_titles(self):
        works = js.parse_javlibrary_star_list(page("star_list_aehvu.html"), f"{BASE}/ja/vl_star.php?list&s=aehvu", "七ツ森りり")
        self.assertEqual(len(works), 20)
        first = works[0]
        self.assertEqual((first["code"], first["date"], first["vid"]), ("SIVR-513", "2026-09-25", "javme3t42a"))
        self.assertFalse(first["title"].startswith("SIVR-513"))
        self.assertFalse(first["title"].endswith("七ツ森りり"))
        self.assertEqual(first["url"], f"{BASE}/cn/javme3t42a.html")
        self.assertEqual([w["date"] for w in works], sorted((w["date"] for w in works), reverse=True))

    def test_thumbs_become_full_covers(self):
        covers = js.parse_javlibrary_star_thumbs(page("star_thumbs_aehvu.html"), f"{BASE}/ja/vl_star.php?s=aehvu")
        self.assertTrue(covers["javme3t2y4"].endswith("snos400pl.jpg"))

    def test_cast_and_name_matching(self):
        stars = js.parse_javlibrary_cast(page("detail_SONE-573.html"))
        self.assertEqual(stars, [{"id": "aehvu", "name": "七ツ森りり", "aliases": []}])
        self.assertEqual(js.match_javlibrary_star(stars, ["七ツ森 りり"])["id"], "aehvu")
        self.assertIsNone(js.match_javlibrary_star(stars, ["七ツ森"]))
        alias = [{"id": "x1", "name": "森沢かな（飯岡かなこ）", "aliases": []}]
        self.assertEqual(js.match_javlibrary_star(alias, ["飯岡かなこ"])["id"], "x1")
        plain = [{"id": "x2", "name": "森沢かな", "aliases": []}]
        self.assertEqual(js.match_javlibrary_star(plain, ["森沢かな（飯岡かなこ）"])["id"], "x2")


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.p = patch.object(js, "JAVLIBRARY_STARS_FILE", os.path.join(self.tmp.name, "stars.json"))
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_resolve_once_then_cached(self):
        calls = []

        async def fake_fetch(session, url, headers=None):
            calls.append(url)
            return page("detail_SONE-573.html"), 200
        with patch.object(js, "_fetch_text", fake_fetch):
            star = asyncio.run(js.resolve_javlibrary_star(None, ["七ツ森りり"], ["SONE-573"]))
            again = asyncio.run(js.resolve_javlibrary_star(None, ["七ツ森りり"], ["SONE-573"]))
        self.assertEqual(star["id"], "aehvu")
        self.assertEqual(again["id"], "aehvu")
        self.assertEqual(len(calls), 1)
        self.assertIn("七ツ森りり", json.load(open(js.JAVLIBRARY_STARS_FILE)))

    def test_wrong_actress_is_not_resolved(self):
        async def fake_fetch(session, url, headers=None):
            return page("detail_SONE-573.html"), 200
        with patch.object(js, "_fetch_text", fake_fetch):
            self.assertIsNone(asyncio.run(js.resolve_javlibrary_star(None, ["河北彩伽"], ["SONE-573"])))

    def test_star_works_join_dates_and_covers(self):
        pages = {
            f"{BASE}/ja/vl_star.php?list&mode=2&s=aehvu&page=1": page("star_list_aehvu.html"),
            
            f"{BASE}/ja/vl_star.php?mode=2&s=aehvu&page=1": page("star_thumbs_aehvu.html"),
        }

        async def fake_fetch(session, url, headers=None):
            return pages[url], 200
        with patch.object(js, "_fetch_text", fake_fetch):
            works = asyncio.run(js.fetch_javlibrary_star_works(None, {"id": "aehvu", "name": "七ツ森りり"}))
        snos = next(w for w in works if w["code"] == "SNOS-400")
        self.assertEqual(snos["source"], "javlibrary")
        self.assertTrue(snos["image"].endswith("snos400pl.jpg"))
        self.assertRegex(snos["date"], r"\d{4}-\d{2}-\d{2}")


class BotIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_javlibrary_first_wins_merge_and_gets_known_codes(self):
        import bot
        jl_works = [{"code": "SNOS-400", "date": "2026-10-01", "title": "JL title", "url": "u", "image": "i", "source": "javlibrary"}]
        db_works = [{"code": "SNOS-400", "date": "2026-10-02", "title": "JavDB title", "url": "u2", "image": "", "source": "javdb"},
                    {"code": "SNOS-399", "date": "2026-09-01", "title": "older", "url": "u3", "image": "", "source": "javdb"}]
        fake_jl = AsyncMock(return_value=("七ツ森りり", jl_works))
        with patch.object(bot, "source_order_for_actress", return_value=["javlibrary", "javdb"]), \
                patch.object(bot, "fetch_text", AsyncMock(return_value=("<html/>", 200))), \
                patch.object(bot, "scraper_fetch_text", AsyncMock(return_value=("<html/>", 200))), \
                patch.object(bot, "parse_javdb_list", return_value=db_works), \
                patch.object(js, "fetch_javlibrary_actress_works", fake_jl):
            canonical, works, _, warning = await bot.fetch_actress_works("七ツ森りり", limit=10, known_codes=["OLD-001"])
        self.assertIsNone(warning)
        self.assertEqual(canonical, "七ツ森りり")
        top = next(w for w in works if w["code"] == "SNOS-400")
        self.assertEqual(top["title"], "JL title")          # JavLibrary has priority
        self.assertEqual(top["source"], "javlibrary")
        self.assertIn("SNOS-399", [w["code"] for w in works])
        names, codes = fake_jl.await_args.args
        self.assertIn("SNOS-400", codes)
        self.assertIn("OLD-001", codes)

    async def test_seek_buttons_skip_jellyfin_and_downloaded(self):
        import bot
        works = [{"code": "A-001"}, {"code": "B-002"}, {"code": "C-003"}]
        with patch.object(bot.app_core, "jellyfin_codes_presence", AsyncMock(return_value={"A-001": {"in_jellyfin": True}})), \
                patch.object(bot.app_core, "download_codes_presence", AsyncMock(return_value={"B-002": {"download_done": True}})):
            self.assertEqual([w["code"] for w in await bot.addable_works(works)], ["C-003"])


class ActressPageButtonTests(unittest.TestCase):
    def test_add_button_hidden_for_jellyfin_or_downloaded(self):
        src = (Path(__file__).parent.parent / "web.py").read_text(encoding="utf-8")
        self.assertIn("(w.in_jellyfin||w.download_done)?''", src)


if __name__ == "__main__":
    unittest.main()


class NewWorkDetectionTests(unittest.IsolatedAsyncioTestCase):
    def test_latest_skips_compilations(self):
        import app_core
        works = [
            {"code": "OFJE-679", "date": "2026-12-08", "title": "長身美女たち 7時間", "is_compilation": True},
            {"code": "MIZD-572", "date": "2026-12-08", "title": "感度良好"},
            {"code": "CEAD-778", "date": "2026-12-01", "title": "無限クンニで失神寸前になる人気AV女優15人"},
            {"code": "REBDB-1076", "date": "2026-12-01", "title": "Rei3 Exotic Escape・神木麗 ブルーレイエディション"},
            {"code": "ADN-796", "date": "2026-12-01", "title": "美脚キャビンアテンダント"},
        ]
        self.assertEqual(app_core.latest_original_work(works)["code"], "ADN-796")

    async def test_refresh_does_not_alert_on_compilation_or_older_work(self):
        import app_core
        items = [{"name": "星宮一花", "latest_seen": "ADN-796", "last_works": []},
                 {"name": "宮下玲奈", "latest_seen": "MIDA-895", "last_works": []}]
        results = {
            "星宮一花": [{"code": "OFJE-679", "date": "2026-12-08", "title": "7時間", "is_compilation": True},
                     {"code": "ADN-796", "date": "2026-12-01", "title": "x"}],
            "宮下玲奈": [{"code": "MIDA-901", "date": "2026-12-22", "title": "new"},
                     {"code": "MIDA-895", "date": "2026-12-15", "title": "old"}],
        }

        async def fake_fetch(name, limit=5, known_codes=None):
            return name, results[name], name, None
        saved = {}

        async def fake_merge(item, include_new_work=False):
            saved[item["name"]] = (dict(item), include_new_work)
        with patch("bot.fetch_actress_works", fake_fetch), \
                patch.object(app_core, "get_actress_watchlist", AsyncMock(return_value=items)), \
                patch.object(app_core, "_merge_actress_item", fake_merge), \
                patch.object(app_core, "update_json", AsyncMock()), \
                patch.object(app_core, "asyncio") as aio:
            aio.sleep = AsyncMock()
            res = await app_core.refresh_actress_works(delay_seconds=0)
        self.assertEqual([u["latest"] for u in res["updates"]], ["MIDA-901"])
        self.assertEqual(saved["星宮一花"][0]["latest_seen"], "ADN-796")
        self.assertFalse(saved["星宮一花"][0].get("has_new_work"))

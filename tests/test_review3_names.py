"""Review 3: actress names follow JavLibrary; star cache; scan tool; merge tool safety."""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import jav_scraper as js

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import javlibrary_actor_scan as scan  # noqa: E402
import merge_actor_folders as merge  # noqa: E402

ALIASES = {"aliases": {"三上悠亞": "三上悠亜", "森沢かな": "森沢かな"}, "placeholders": ["佚名"]}


def jl_page(code, stars):
    """Minimal JavLibrary /ja/ detail page; stars = [(id, name, [aliases])]."""
    cast = "".join(
        f'<span id="cast{i}" class="cast"><span class="star"><a href="vl_star.php?s={sid}" rel="tag">{name}</a></span>'
        + "".join(f'<span class="alias">{a}</span>' for a in aliases) + "</span> "
        for i, (sid, name, aliases) in enumerate(stars))
    return (f'<html><head><title>{code} t - JAVLibrary</title></head><body>'
            f'<div id="video_title"><h3 class="post-title text"><a href="x">{code} タイトル</a></h3></div>'
            f'<div id="video_id" class="item"><table><tr><td class="header">品番:</td><td class="text">{code}</td>'
            f'<td class="icon"></td></tr></table></div>'
            f'<div id="video_cast" class="item"><table><tr><td class="header">出演者:</td><td class="text">{cast}</td>'
            f'<td class="icon"></td></tr></table></div></body></html>')


def fake_detail(pages, calls):
    async def _detail(session, code):
        calls.append(code)
        page = pages.get(code)
        return (page, f"https://www.javlibrary.com/ja/?v={code}") if page else None
    return _detail


def good_meta(code, **kw):
    meta = {"code": code, "title": "タイトル", "url": "u", "cover": "", "actors": ["女優A"], "genres": [],
            "page_code": code, "source": "javbus"}
    meta.update(kw)
    return meta


def star(sid, name, aliases=()):
    return {"id": sid, "name": name, "aliases": list(aliases), "resolved_at": 1}


def nfo(actors, code="X-1"):
    body = "".join(f"\n  <actor>\n    <name>{a}</name>\n  </actor>" for a in actors)
    return f"<?xml version='1.0' encoding='utf-8'?>\n<movie>\n  <title>{code}</title>{body}\n</movie>\n"


class _DummySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.base = Path(self.tmp.name)
        alias_file = self.base / "actor_aliases.json"
        alias_file.write_text(json.dumps(ALIASES, ensure_ascii=False), encoding="utf-8")
        self.stars_file = self.base / "javlibrary_stars.json"
        self.patches = [patch.object(js, "ACTOR_ALIASES_FILE", str(alias_file)),
                        patch.object(js, "JAVLIBRARY_STARS_FILE", str(self.stars_file))]
        for p in self.patches:
            p.start()
        js._actor_alias_cache.update(key=None)
        js._actor_folder_cache.clear()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        js._actor_alias_cache.update(key=None)
        js._actor_folder_cache.clear()
        self.tmp.cleanup()

    def stars(self):
        return json.loads(self.stars_file.read_text(encoding="utf-8")) if self.stars_file.exists() else {}

    def set_aliases(self, aliases):
        (self.base / "actor_aliases.json").write_text(json.dumps({"aliases": aliases, "placeholders": ["佚名"]},
                                                                 ensure_ascii=False), encoding="utf-8")
        js._actor_alias_cache.update(key=None)


class ResolverOrderTests(Base):
    def run_fetch(self, fetchers, pages=None):
        calls = []
        with patch.object(js, "_HAS_CURL_CFFI", False), \
                patch.object(js.aiohttp, "ClientSession", _DummySession), \
                patch.dict(js.FETCHERS, fetchers, clear=True), \
                patch.object(js, "metadata_source_order", lambda: list(fetchers)), \
                patch.object(js, "_javlibrary_detail_page", fake_detail(pages or {}, calls)):
            meta = asyncio.run(js.fetch_metadata("ABC-001"))
        return meta, calls

    def test_javlibrary_metadata_is_used_as_is(self):
        async def jl(session, code):
            return good_meta(code, source="javlibrary", actors=["七ツ森りり"])
        meta, calls = self.run_fetch({"javlibrary": jl})
        self.assertEqual(calls, [])                      # no second JavLibrary lookup
        self.assertEqual(meta["actors"], ["七ツ森りり"])
        self.assertEqual(meta["actor_source"], "javlibrary")
        # star cache is not applied to names that already are JavLibrary names
        js._update_star_cache({js._name_key("七ツ森りり"): star("z", "別人")})
        self.assertEqual(js.canonical_actor_names(meta["actors"], None, from_javlibrary=True), ["七ツ森りり"])

    def test_fallback_metadata_gets_javlibrary_cast_and_caches_only_matching_names(self):
        async def javbus(session, code):
            return good_meta(code, actors=["弥生(夏目なな)", "弥生", "ゆい"])
        page = jl_page("ABC-001", [("nn1", "夏目なな", ["夏目奈々"])])
        meta, calls = self.run_fetch({"javbus": javbus}, {"ABC-001": page})
        self.assertEqual(calls, ["ABC-001"])
        self.assertEqual(meta["actors"], ["夏目なな"])
        self.assertEqual(meta["scraped_actors"], ["弥生(夏目なな)", "弥生", "ゆい"])
        cache = self.stars()
        for key in ("夏目なな", "夏目奈々", js._name_key("弥生(夏目なな)")):
            self.assertEqual(cache[key]["id"], "nn1", key)
        self.assertNotIn("弥生", cache)                  # co-occurring role name never cached
        self.assertNotIn("ゆい", cache)

    def test_javlibrary_failed_in_this_run_is_not_retried_and_blocked_never_fails(self):
        async def jl(session, code):
            raise ValueError("JavLibrary 未找到 (Cloudflare)")

        async def javbus(session, code):
            return good_meta(code, actors=["弥生"])
        meta, calls = self.run_fetch({"javlibrary": jl, "javbus": javbus}, {"ABC-001": jl_page("ABC-001", [("a", "X", [])])})
        self.assertEqual(calls, [])
        self.assertEqual(meta["actors"], ["弥生"])
        self.assertNotIn("actor_source", meta)
        meta, calls = self.run_fetch({"javbus": javbus}, {})   # blocked: detail page None
        self.assertEqual(calls, ["ABC-001"])
        self.assertEqual(meta["actors"], ["弥生"])

    def test_lookup_exception_or_wrong_code_page_is_ignored(self):
        async def javbus(session, code):
            return good_meta(code, actors=["弥生"])

        async def boom(session, code):
            raise RuntimeError("flaresolverr down")
        with patch.object(js, "_HAS_CURL_CFFI", False), patch.object(js.aiohttp, "ClientSession", _DummySession), \
                patch.dict(js.FETCHERS, {"javbus": javbus}, clear=True), \
                patch.object(js, "metadata_source_order", lambda: ["javbus"]), \
                patch.object(js, "_javlibrary_detail_page", boom):
            self.assertEqual(asyncio.run(js.fetch_metadata("ABC-001"))["actors"], ["弥生"])
        meta, _ = self.run_fetch({"javbus": javbus}, {"ABC-001": jl_page("ABC-0012", [("a", "X", [])])})
        self.assertEqual(meta["actors"], ["弥生"])

    def test_blocked_falls_back_to_star_cache_alias_and_full_name_folder(self):
        lib = self.base / "lib"
        for name in ("有岡みう", "弥生(夏目なな)", "黒田なな", "三上悠亜"):
            (lib / name).mkdir(parents=True)
        js._update_star_cache({"黒田なな": star("k1", "黒田なな"), "飯岡かなこ": star("m1", "森沢かな", ["飯岡かなこ"]),
                               "旧名": star("x1", "三上悠亞")})
        self.set_aliases({"三上悠亞": "三上悠亜"})
        out = js.canonical_actor_names(["飯岡かなこ", "さくら(黒田なな)", "旧名", "有冈みう", "弥生", "新人", "佚名"], lib)
        # star cache; paren part via cache; star name then alias table; width/kanji folder; role name stays
        self.assertEqual(out, ["森沢かな", "黒田なな", "三上悠亜", "有岡みう", "弥生", "新人"])

    def test_role_name_main_part_is_never_looked_up(self):
        cache = {"弥生": star("y", "弥生"), "夏目なな": star("nn1", "夏目なな")}
        self.assertEqual(js.resolve_actor_name("弥生(夏目なな)", aliases={}, star_cache=cache), "夏目なな")
        self.assertEqual(js.resolve_actor_name("弥生(夏目なな)", aliases={}, star_cache={"弥生": star("y", "弥生")}),
                         "弥生(夏目なな)")
        self.assertEqual(js.resolve_actor_name("弥生", aliases={}, star_cache={},
                                               existing=js._existing_actor_folders(None)), "弥生")

    def test_yayoi_is_not_filed_into_paren_folder_on_scrape(self):
        src = self.base / "src"
        src.mkdir()
        out = self.base / "out"
        (out / "弥生(夏目なな)").mkdir(parents=True)
        results = []
        for code, extra in (("FC2-PPV-1111111", {"actors": ["弥生"]}),
                            ("FC2-PPV-2222222", {"actors": ["夏目なな"], "actor_source": "javlibrary",
                                                 "scraped_actors": ["弥生(夏目なな)"]})):
            video = src / f"{code}.mp4"
            video.write_bytes(b"v")

            async def meta(c, extra=extra):
                return good_meta(c, **extra)
            with patch.object(js, "fetch_metadata", meta), \
                    patch.object(js, "_download_file", lambda *a: asyncio.sleep(0, False)):
                results.append(asyncio.run(js.scrape_movie(video, out)))
        self.assertEqual(Path(results[0]["video_path"]).parent.parent.name, "弥生")
        self.assertEqual(Path(results[1]["video_path"]).parent.parent.name, "夏目なな")
        self.assertIn("<name>夏目なな</name>", Path(results[1]["nfo_path"]).read_text(encoding="utf-8"))

    def test_folder_name_function(self):
        self.assertEqual(js.actor_folder_name([]), "未知女优")
        self.assertEqual(js.actor_folder_name(["A", "B", "C"]), "A,B,C")
        self.assertEqual(js.actor_folder_name(["A", "B", "C", "D"]), "多人作品")
        long = ["あ" * 30, "い" * 30]                     # 181 bytes joined: never cut mid-name
        self.assertEqual(js.actor_folder_name(long), "多人作品")
        self.assertIs(js._actor_folder_name, js.actor_folder_name)


class StarCacheMergeTests(Base):
    def test_concurrent_writers_keep_every_entry(self):
        def writer(i):
            for j in range(5):
                js._update_star_cache({f"k{i}_{j}": star(f"s{i}", f"n{i}")})
        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.stars()), 40)

    def test_resolve_merges_into_fresh_data_and_miss_never_replaces_star(self):
        async def fetch(session, url, headers=None):
            # another writer saves while this resolver is "on the network"
            js._update_star_cache({"other": star("o1", "他人")})
            return jl_page("SONE-573", [("aehvu", "七ツ森りり", [])]), 200
        with patch.object(js, "_fetch_text", fetch):
            found = asyncio.run(js.resolve_javlibrary_star(None, ["七ツ森りり"], ["SONE-573"]))
        self.assertEqual(found["id"], "aehvu")
        cache = self.stars()
        self.assertEqual(cache["other"]["id"], "o1")
        self.assertEqual(cache["七ツ森りり"]["id"], "aehvu")
        js._update_star_cache({"七ツ森りり": {"miss_until": 9999999999}})
        self.assertEqual(self.stars()["七ツ森りり"]["id"], "aehvu")


class ScanToolTests(Base):
    PAGES = {
        "ABC-001": jl_page("ABC-001", [("nn1", "夏目なな", [])]),
        "ABC-002": jl_page("ABC-002", [("nn1", "夏目なな", []), ("zz", "別人", [])]),
        "ABC-003": jl_page("ABC-003", [("mi1", "有岡みう", [])]),
        "ABC-004": jl_page("ABC-004", [("mk1", "森沢かな", ["飯岡かなこ"])]),
        "ABC-005": jl_page("ABC-005", [("bt1", "別人", [])]),
        "ABC-006": jl_page("ABC-006", [("bt1", "別人", [])]),
    }

    def setUp(self):
        super().setUp()
        self.root = self.base / "JAV_Sorted"
        layout = {"夏目なな": ["ABC-001"], "弥生(夏目なな)": ["ABC-002", "notes"], "有冈みう": ["ABC-003"],
                  "飯岡かなこ": ["ABC-004"], "ミステリー": ["ABC-005", "ABC-006", "ABC-008"], "ブロック": ["ABC-007"],
                  "空": ["extras"], "A,B": ["ABC-001"], "未知女优": ["ABC-001"], "多人作品": ["ABC-001"],
                  "佚名": ["ABC-001"], "夏目なな (2)": ["ABC-001"]}
        for folder, subs in layout.items():
            for sub in subs:
                d = self.root / folder / sub
                d.mkdir(parents=True)
                (d / f"{sub}.nfo").write_text(nfo([folder], sub), encoding="utf-8")
        self.state = str(self.base / "javlibrary_actor_scan.json")
        self.before = tree(self.root)

    def run_scan(self, **kw):
        calls = []
        with patch.object(js, "_javlibrary_detail_page", fake_detail(self.PAGES, calls)):
            state = asyncio.run(scan.scan(self.root, self.state, session=object(), log=lambda *a: None, **kw))
        return state, calls

    def test_classification_cache_and_read_only(self):
        state, calls = self.run_scan()
        f = state["folders"]
        self.assertEqual(set(f), {"夏目なな", "弥生(夏目なな)", "有冈みう", "飯岡かなこ", "ミステリー", "ブロック", "空"})
        self.assertEqual(f["夏目なな"]["status"], "same")
        self.assertEqual((f["弥生(夏目なな)"]["status"], f["弥生(夏目なな)"]["javlibrary_name"]), ("match", "夏目なな"))
        self.assertEqual((f["有冈みう"]["status"], f["有冈みう"]["javlibrary_name"]), ("match", "有岡みう"))
        self.assertEqual((f["飯岡かなこ"]["status"], f["飯岡かなこ"]["javlibrary_name"]), ("match", "森沢かな"))
        self.assertEqual((f["ミステリー"]["status"], f["ミステリー"]["suggested_name"]), ("uncertain", "別人"))
        self.assertEqual(f["ミステリー"]["codes"], ["ABC-005", "ABC-006"])          # at most 2 codes
        self.assertEqual(f["ブロック"]["status"], "not_found")
        self.assertEqual(f["空"]["status"], "not_found")
        self.assertNotIn("ABC-008", calls)
        self.assertEqual(tree(self.root), self.before)                              # library untouched
        cache = self.stars()
        self.assertEqual(cache[js._name_key("弥生(夏目なな)")]["name"], "夏目なな")
        self.assertEqual(cache[js._name_key("有冈みう")]["name"], "有岡みう")
        self.assertNotIn(js._name_key("ミステリー"), cache)                          # uncertain is never cached
        s = scan.summary(state, self.root)
        self.assertEqual(s["counts"], {"match": 3, "same": 1, "uncertain": 1, "not_found": 2})
        self.assertIn(("有冈みう", "有岡みう"), s["renames"])
        # resumable: nothing left to fetch; --rescan fetches again
        _, calls = self.run_scan()
        self.assertEqual(calls, [])
        _, calls = self.run_scan(rescan=True)
        self.assertTrue(calls)

    def test_limit_saves_after_every_folder(self):
        state, _ = self.run_scan(limit=2)
        self.assertEqual(len(state["folders"]), 2)
        on_disk = json.loads(Path(self.state).read_text(encoding="utf-8"))
        self.assertEqual(set(on_disk["folders"]), set(state["folders"]))
        state, _ = self.run_scan(limit=2)
        self.assertEqual(len(state["folders"]), 4)

    def test_merge_dry_run_targets_javlibrary_names(self):
        self.run_scan()
        (self.root / "X,有冈みう" / "ABC-009").mkdir(parents=True)
        (self.root / "X,有冈みう" / "ABC-009" / "ABC-009.nfo").write_text(nfo(["X", "有冈みう"], "ABC-009"), encoding="utf-8")
        plan = merge.build_plan(self.root)
        moves = {str(Path(s).relative_to(self.root)): str(Path(d).relative_to(self.root)) for s, d in plan["moves"]}
        self.assertEqual(moves["有冈みう/ABC-003"], "有岡みう/ABC-003")
        self.assertEqual(moves["弥生(夏目なな)/ABC-002"], "夏目なな/ABC-002")
        self.assertEqual(moves["飯岡かなこ/ABC-004"], "森沢かな/ABC-004")
        self.assertEqual(moves["X,有冈みう/ABC-009"], "X,有岡みう/ABC-009")
        self.assertFalse(any(s.startswith(("ミステリー", "ブロック", "夏目なな/")) for s in moves), moves)
        self.assertIn(str(self.root / "有冈みう/ABC-003/ABC-003.nfo"), plan["nfo_edits"])
        self.assertNotIn(str(self.root / "ミステリー/ABC-005/ABC-005.nfo"), plan["nfo_edits"])


class MergeSafetyTests(Base):
    def setUp(self):
        super().setUp()
        self.root = self.base / "JAV_Sorted"
        for rel, actors in (("三上悠亞/SSIS-001", ["三上悠亞"]), ("三上悠亞/SSIS-002", ["三上悠亞"]),
                            ("三上悠亞,X/SSIS-003", ["三上悠亞", "X"])):
            d = self.root / rel
            d.mkdir(parents=True)
            (d / f"{d.name}.nfo").write_text(nfo(actors, d.name), encoding="utf-8")
            (d / f"{d.name}.mp4").write_bytes(b"v")
        self.logs = self.base / "logs"
        self.logs.mkdir()

    def test_undo_skips_changed_nfo_and_unreverted_move(self):
        before = tree(self.root)
        plan = merge.build_plan(self.root)
        log, done = merge.apply_plan(self.root, plan, self.logs)
        self.assertEqual((done["moved"], done["nfo"], done["errors"]), (3, 3, []))
        entries = [json.loads(l) for l in Path(log).read_text(encoding="utf-8").splitlines()]
        nfo_entries = [e for e in entries if e["op"] == "nfo"]
        moved = Path(self.root / "三上悠亜/SSIS-001/SSIS-001.nfo")
        self.assertEqual(hashlib.sha256(moved.read_bytes()).hexdigest(),
                         next(e["sha256"] for e in nfo_entries if e["path"].endswith("SSIS-001.nfo")))
        moved.write_text(nfo(["user edit"], "SSIS-001"), encoding="utf-8")    # edited after apply
        (self.root / "三上悠亞,X/SSIS-003").mkdir(parents=True)                # source path re-occupied
        summary = merge.undo(log)
        self.assertEqual(summary["moves_reverted"], 2)
        self.assertEqual(summary["nfo_restored"], 1)
        reasons = {Path(s["path"]).name: s["reason"] for s in summary["skipped"]}
        self.assertIn("changed", reasons["SSIS-001.nfo"])
        self.assertIn("not moved back", reasons["SSIS-003.nfo"])
        self.assertIn("user edit", (self.root / "三上悠亞/SSIS-001/SSIS-001.nfo").read_text(encoding="utf-8"))
        self.assertIn("三上悠亞", (self.root / "三上悠亞/SSIS-002/SSIS-002.nfo").read_text(encoding="utf-8"))
        self.assertIn("三上悠亜", (self.root / "三上悠亜,X/SSIS-003/SSIS-003.nfo").read_text(encoding="utf-8"))
        self.assertNotEqual(tree(self.root), before)

    def test_apply_continues_past_bad_nfo_and_failed_rename(self):
        plan = merge.build_plan(self.root)
        bad = self.root / "三上悠亞/SSIS-002/SSIS-002.nfo"
        bad.write_text("<movie><actor><name>三上悠亞</name></actor>", encoding="utf-8")   # broken after planning
        real_rename = os.rename

        def rename(src, dst):
            if str(src).endswith("SSIS-003"):
                raise PermissionError("denied")
            return real_rename(src, dst)
        with patch.object(merge.os, "rename", rename):
            log, done = merge.apply_plan(self.root, plan, self.logs)
        self.assertEqual({e["stage"] for e in done["errors"]}, {"nfo", "move"})
        self.assertEqual(done["moved"], 2)
        self.assertTrue((self.root / "三上悠亜/SSIS-001/SSIS-001.mp4").is_file())
        self.assertTrue((self.root / "三上悠亜/SSIS-002/SSIS-002.mp4").is_file())
        self.assertTrue((self.root / "三上悠亞,X/SSIS-003/SSIS-003.mp4").is_file())
        self.assertFalse((self.root / "三上悠亜,X").exists())                   # created parent cleaned up
        self.assertFalse((self.root / "三上悠亞").exists())                       # emptied folder removed
        ops = [json.loads(l)["op"] for l in Path(log).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(ops.count("error"), 2)
        self.assertEqual(ops[-1], "end")
        self.assertFalse(list(self.root.rglob("*.tmp-merge")))

    def test_dry_run_reports_invalid_and_unwritable_nfos(self):
        bad = self.root / "三上悠亞/SSIS-002/SSIS-002.nfo"
        bad.write_text("<movie><actor><name>三上悠亞</name></actor>", encoding="utf-8")
        locked = str(self.root / "三上悠亞/SSIS-001/SSIS-001.nfo")
        real_access = os.access
        with patch.object(merge.os, "access", lambda p, m: False if str(p) == locked else real_access(p, m)):
            plan = merge.build_plan(self.root)
        problems = {Path(p["path"]).name: p["reason"] for p in plan["problems"]}
        self.assertIn("not valid XML", problems["SSIS-002.nfo"])
        self.assertIn("not writable", problems["SSIS-001.nfo"])
        self.assertEqual([Path(p).name for p in plan["nfo_edits"]], ["SSIS-003.nfo"])

    def test_width_only_star_name_does_not_rename(self):
        d = self.root / "ＲＩＯ" / "SSNI-001"
        d.mkdir(parents=True)
        (d / "SSNI-001.nfo").write_text(nfo(["ＲＩＯ"], "SSNI-001"), encoding="utf-8")
        js._update_star_cache({js._name_key("ＲＩＯ"): star("r1", "RIO")})
        plan = merge.build_plan(self.root)
        self.assertFalse(any("ＲＩＯ" in s for s, _ in plan["moves"]))
        self.assertFalse(any("SSNI-001" in p for p in plan["nfo_edits"]))


if __name__ == "__main__":
    unittest.main()

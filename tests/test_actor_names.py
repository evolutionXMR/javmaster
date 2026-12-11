"""One person = one folder / one NFO name: canonicalisation and the merge tool."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jav_scraper as js

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import merge_actor_folders as merge  # noqa: E402

ALIASES = {
    "aliases": {
        "森沢かな（飯岡かなこ）": "森沢かな",
        "飯岡かなこ": "森沢かな",
        "三上悠亞": "三上悠亜",
        "北條麻妃": "北条麻妃",
    },
    "placeholders": ["佚名"],
}


def nfo(actors, code="X-1"):
    body = "".join(f"\n  <actor>\n    <name>{a}</name>\n  </actor>" for a in actors)
    return f"<?xml version='1.0' encoding='utf-8'?>\n<movie>\n  <title>{code}</title>{body}\n</movie>\n"


class TmpMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.base = Path(self.tmp.name)
        self.alias_file = self.base / "actor_aliases.json"
        self.alias_file.write_text(json.dumps(ALIASES, ensure_ascii=False), encoding="utf-8")
        self.patches = [patch.object(js, "ACTOR_ALIASES_FILE", str(self.alias_file)),
                        patch.object(js, "JAVLIBRARY_STARS_FILE", str(self.base / "javlibrary_stars.json"))]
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


class CanonicalNameTests(TmpMixin, unittest.TestCase):
    def test_key_and_alias_split(self):
        self.assertEqual(js.actor_key("三上悠亞"), js.actor_key("三上悠亜"))
        self.assertEqual(js.actor_key("铃木真夕"), js.actor_key("鈴木真夕"))
        self.assertEqual(js.actor_key("有冈みう"), js.actor_key("有岡みう"))
        self.assertNotEqual(js.actor_key("七嶋舞"), js.actor_key("七島舞"))   # not folded on purpose
        self.assertEqual(js.split_actor_aliases("森沢かな（飯岡かなこ）"), ("森沢かな", ["飯岡かなこ"]))
        self.assertEqual(js.split_actor_aliases("森沢かな(飯岡かなこ)"), ("森沢かな", ["飯岡かなこ"]))
        self.assertEqual(js.split_actor_aliases("大槻ひびき (2)"), ("大槻ひびき", []))
        self.assertEqual(js.split_actor_aliases("真咲南朋（楓モモ、安藤なつ妃）")[1], ["楓モモ", "安藤なつ妃"])

    def test_alias_table_placeholders_and_paren_strip(self):
        out = js.canonical_actor_names(["飯岡かなこ", "三上悠亞", "佚名", "北條麻妃", "某某（别名）"])
        self.assertEqual(out, ["森沢かな", "三上悠亜", "北条麻妃", "某某（别名）"])   # paren kept when unknown
        self.assertEqual(js.canonical_actor_names(["森沢かな（飯岡かなこ）", "森沢かな"]), ["森沢かな"])

    def test_existing_folder_is_reused(self):
        lib = self.base / "lib"
        for name in ("有岡みう", "弥生(夏目なな)", "夏目なな", "A,B", "多人作品", "Rio（柚木ティナ）", "黒田なな"):
            (lib / name).mkdir(parents=True)
        self.assertEqual(js.canonical_actor_names(["有冈みう"], lib), ["有岡みう"])
        self.assertEqual(js.canonical_actor_names(["Rio(柚木ティナ)"], lib), ["Rio（柚木ティナ）"])
        self.assertEqual(js._actor_folder_name(js.canonical_actor_names(["Rio(柚木ティナ)"], lib)), "Rio（柚木ティナ）")
        # Folder reuse is by FULL name only: a parenthesised part or a bare role
        # name no longer pulls a work into another folder (JavLibrary names rule;
        # the star cache maps 'さくら(黒田なな)' -> 黒田なな, see test_review3_names).
        self.assertEqual(js.canonical_actor_names(["さくら(黒田なな)"], lib), ["さくら(黒田なな)"])
        self.assertEqual(js.canonical_actor_names(["夏目なな"], lib), ["夏目なな"])
        self.assertEqual(js.canonical_actor_names(["弥生"], lib), ["弥生"])
        self.assertEqual(js.canonical_actor_names(["新人"], lib), ["新人"])

    def test_scrape_uses_canonical_folder_and_nfo_name(self):
        src = self.base / "src"
        src.mkdir()
        video = src / "SSIS-698.mp4"
        video.write_bytes(b"v")
        out = self.base / "out"
        (out / "相沢みなみ").mkdir(parents=True)

        async def meta(code):
            return {"code": code, "title": "t", "actors": ["三上悠亞", "相澤みなみ"], "genres": [], "cover": "",
                    "url": "u", "source": "javbus", "page_code": code}
        with patch.object(js, "fetch_metadata", meta), patch.object(js, "_download_file", lambda *a: asyncio.sleep(0, False)):
            result = asyncio.run(js.scrape_movie(video, out))
        self.assertEqual(Path(result["video_path"]).parent.parent.name, "三上悠亜,相沢みなみ")
        text = Path(result["nfo_path"]).read_text(encoding="utf-8")
        self.assertIn("<name>三上悠亜</name>", text)
        self.assertIn("<name>相沢みなみ</name>", text)


class MergeToolTests(TmpMixin, unittest.TestCase):
    def make(self, rel, actors=None, video=True):
        d = self.root / rel
        d.mkdir(parents=True)
        code = d.name
        (d / f"{code}.nfo").write_text(nfo(actors or [], code), encoding="utf-8")
        if video:
            (d / f"{code}.mp4").write_bytes(b"v")
        return d

    def setUp(self):
        super().setUp()
        self.root = self.base / "JAV_Sorted"
        self.make("森沢かな/MEYD-001", ["森沢かな（飯岡かなこ）"])
        self.make("森沢かな（飯岡かなこ）/MEYD-002", ["森沢かな（飯岡かなこ）"])
        self.make("森沢かな(飯岡かなこ)/2023/MEYD-003", ["森沢かな"])
        self.make("森沢かな(飯岡かなこ)/MEYD-001", ["森沢かな（飯岡かなこ）"])        # conflict
        self.make("大槻ひびき (2)/ABP-100", ["大槻ひびき"])
        self.make("大槻ひびき/ABP-101", ["大槻ひびき"])
        self.make("佚名/MIAB-225", ["佐野ゆま"])
        self.make("佚名/HAWA-310", ["佚名"])
        self.make("佚名 (2)/DVMM-128", ["佚名"])
        self.make("三上悠亞,新ありな/SSIS-698", ["三上悠亞", "新ありな"])
        self.make("北條麻妃/ACHJ-040", ["北條麻妃"])
        self.make("北条麻妃/OLM-133", ["波多野結衣", "北条麻妃"])
        self.make("有冈みう/JUFE-472", ["有冈みう"])
        self.make("有岡みう/MIAB-473", ["有岡みう"])
        self.make("弥生(夏目なな)/FC2-PPV-1", ["弥生(夏目なな)"])
        self.make("夏目なな/051424-001", ["夏目なな"])
        (self.root / "森沢かな（飯岡かなこ）" / "folder.jpg").write_bytes(b"j")
        long_combo = "JULIA,佐山愛,夕季ちとせ,藤森里穂,推川ゆうり,水川スミレ,姫咲はな,瀬名ひかり,真木今日子,椿りか,安倍亜沙美"  # real, >120 bytes
        self.make(f"{long_combo}/OFJE-001", ["JULIA"])
        self.make("Rio（柚木ティナ）/SSNI-001", ["Rio（柚木ティナ）"])
        self.make("170㎝の美脚少女/XX-001", ["170㎝の美脚少女"])
        self.before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))

    def test_dry_run_changes_nothing_and_plans_correctly(self):
        plan = merge.build_plan(self.root)
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), self.before)
        moves = {str(Path(s).relative_to(self.root)): str(Path(d).relative_to(self.root)) for s, d in plan["moves"]}
        self.assertEqual(moves["森沢かな（飯岡かなこ）/MEYD-002"], "森沢かな/MEYD-002")
        self.assertEqual(moves["森沢かな(飯岡かなこ)/2023/MEYD-003"], "森沢かな/2023/MEYD-003")
        self.assertEqual(moves["大槻ひびき (2)/ABP-100"], "大槻ひびき/ABP-100")
        self.assertEqual(moves["佚名/MIAB-225"], "佐野ゆま/MIAB-225")
        self.assertEqual(moves["佚名/HAWA-310"], "未知女优/HAWA-310")
        self.assertEqual(moves["佚名 (2)/DVMM-128"], "未知女优/DVMM-128")
        self.assertEqual(moves["三上悠亞,新ありな/SSIS-698"], "三上悠亜,新ありな/SSIS-698")
        self.assertEqual(moves["北條麻妃/ACHJ-040"], "北条麻妃/ACHJ-040")
        self.assertNotIn("森沢かな/MEYD-001", moves)
        # names that need no decision are never renamed (no width change, no truncation)
        self.assertFalse(any(s.startswith(("Rio", "170", "JULIA")) for s in moves), moves.keys())
        self.assertEqual([str(Path(s).relative_to(self.root)) for s, _ in plan["conflicts"]], ["森沢かな(飯岡かなこ)/MEYD-001"])
        undecided = [set(g) for g in plan["undecided"]]
        self.assertIn({"有冈みう", "有岡みう"}, undecided)          # no alias decision yet -> untouched
        self.assertIn({"夏目なな", "弥生(夏目なな)"}, undecided)
        self.assertFalse(any(str(Path(s).relative_to(self.root)).startswith(("有冈", "弥生")) for s, _ in plan["moves"]))

    def test_apply_then_undo(self):
        plan = merge.build_plan(self.root)
        log, done = merge.apply_plan(self.root, plan, self.base)
        self.assertEqual(done["skipped"], [])
        r = self.root
        self.assertTrue((r / "森沢かな/MEYD-002/MEYD-002.mp4").is_file())
        self.assertTrue((r / "森沢かな/2023/MEYD-003/MEYD-003.mp4").is_file())
        self.assertTrue((r / "未知女优/HAWA-310").is_dir())
        self.assertTrue((r / "佐野ゆま/MIAB-225").is_dir())
        self.assertFalse((r / "大槻ひびき (2)").exists())
        self.assertFalse((r / "佚名").exists())
        self.assertFalse((r / "北條麻妃").exists())
        # conflict and loose file keep their folder
        self.assertTrue((r / "森沢かな(飯岡かなこ)/MEYD-001/MEYD-001.mp4").is_file())
        self.assertTrue((r / "森沢かな（飯岡かなこ）/folder.jpg").is_file())
        n = (r / "森沢かな/MEYD-001/MEYD-001.nfo").read_text(encoding="utf-8")
        self.assertIn("<name>森沢かな</name>", n)
        self.assertNotIn("飯岡", n)
        self.assertNotIn("佚名", (r / "未知女优/HAWA-310/HAWA-310.nfo").read_text(encoding="utf-8"))
        self.assertIn("<name>北条麻妃</name>", (r / "北条麻妃/ACHJ-040/ACHJ-040.nfo").read_text(encoding="utf-8"))
        self.assertIn("<name>三上悠亜</name>", (r / "三上悠亜,新ありな/SSIS-698/SSIS-698.nfo").read_text(encoding="utf-8"))
        # untouched decisions
        self.assertIn("<name>有冈みう</name>", (r / "有冈みう/JUFE-472/JUFE-472.nfo").read_text(encoding="utf-8"))
        merge.undo(log)
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), self.before)
        self.assertIn("森沢かな（飯岡かなこ）", (r / "森沢かな/MEYD-001/MEYD-001.nfo").read_text(encoding="utf-8"))
        self.assertIn("佚名", (r / "佚名/HAWA-310/HAWA-310.nfo").read_text(encoding="utf-8"))

    def test_existing_destination_is_never_overwritten(self):
        plan = merge.build_plan(self.root)
        src, dst = next((s, d) for s, d in plan["moves"] if s.endswith("ABP-100"))
        Path(dst).mkdir(parents=True)            # appears after planning
        _, done = merge.apply_plan(self.root, plan, self.base)
        self.assertIn(src, done["skipped"])
        self.assertTrue(Path(src, "ABP-100.mp4").is_file())


if __name__ == "__main__":
    unittest.main()

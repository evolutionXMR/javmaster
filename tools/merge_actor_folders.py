"""Merge actress folders that are the same person, inside JAV_Sorted.

Run inside the JavMaster container (paths are container paths):

    python tools/merge_actor_folders.py                 # dry run: print plan only
    python tools/merge_actor_folders.py --apply         # move + rewrite NFOs
    python tools/merge_actor_folders.py --undo LOG      # revert one applied run

Names follow JavLibrary. Decisions come from the same shared resolver the
scraper uses (``jav_scraper.resolve_actor_name``), so a merged person stays
merged on future scrapes:

1. the JavLibrary star cache (``javlibrary_stars.json`` in DATA_DIR, filled by
   scrapes and by ``tools/javlibrary_actor_scan.py``) -> JavLibrary name;
2. ``actor_aliases.json`` (DATA_DIR), the manual override table:

    {"aliases": {"三上悠亞": "三上悠亜", "森沢かな（飯岡かなこ）": "森沢かな"},
     "placeholders": ["佚名"]}

Typical flow: ``python tools/javlibrary_actor_scan.py`` (fills the star cache),
then this tool as a dry run, then ``--apply``.

What it does:
* "X (2)" copy folders are merged into "X".
* Every name in a folder (single or comma-joined) is mapped through the star
  cache + alias table; the new folder name comes from the scraper's shared
  ``actor_folder_name`` (none -> 未知女优, 1-3 names, >3 -> 多人作品).
  Placeholder-only folders (佚名) are re-filed per movie from the NFO actors.
  A folder is never renamed only because of width normalisation/truncation.
* Movie directories are moved with os.rename (same filesystem); an existing
  destination is never overwritten (reported as a conflict, source kept).
* NFO <actor><name> values are rewritten to the canonical name and
  placeholder actors removed; each original NFO is backed up first and the
  sha256 of the rewritten file is logged. The dry run reports NFOs that are
  not valid XML or not writable (they are left alone).
* --apply never stops on one bad item: errors are logged ({"op": "error"}),
  the rest continues, the "end" record and empty-folder cleanup still run.
* --undo restores an NFO backup only if the movie folder was moved back (or
  never moved) and the NFO still has the hash logged at apply time; skipped
  and failed entries are summarised.
* Only directories that became empty are removed. No file is ever deleted.
* Name groups that look like the same person but have no alias decision are
  listed as "needs a decision" and left untouched.
"""
import argparse
import collections
import hashlib
import html
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import jav_scraper as js  # noqa: E402

VIDEO_EXTS = js.VIDEO_EXTS
ACTOR_NAME_RE = re.compile(r"(<actor>\s*<name>)(.*?)(</name>)", re.S)
ACTOR_BLOCK_RE = re.compile(r"\s*<actor>\s*<name>(.*?)</name>.*?</actor>", re.S)


def is_movie_dir(path: Path) -> bool:
    try:
        return any(p.is_file() and (p.suffix.lower() == ".nfo" or p.suffix.lower() in VIDEO_EXTS) for p in path.iterdir())
    except OSError:
        return False


def movie_dirs(top: Path):
    """Movie directories under an actress folder (handles extra year levels)."""
    stack = [top]
    while stack:
        current = stack.pop()
        for child in sorted(current.iterdir()):
            if not child.is_dir() or child.is_symlink() or child.name == "extrafanart":
                continue
            if is_movie_dir(child):
                yield child
            else:
                stack.append(child)


def nfo_actors(movie: Path) -> list[str]:
    for nfo in sorted(movie.glob("*.nfo")):
        try:
            return [(a.text or "").strip() for a in ET.parse(nfo).getroot().findall("actor/name") if (a.text or "").strip()]
        except Exception:
            continue
    return []


def _same_spelling(a: str, b: str) -> bool:
    """Equal up to width (NFKC) and surrounding spaces: not worth a rename."""
    return unicodedata.normalize("NFKC", str(a or "")).strip() == unicodedata.normalize("NFKC", str(b or "")).strip()


class Mapper:
    """Per-name decision via the scraper's shared resolver (star cache -> alias table)."""

    def __init__(self, aliases=None, star_cache=None):
        loaded, extra = js._load_actor_aliases()
        self.aliases = loaded if aliases is None else aliases
        self.star_cache = js._load_star_cache() if star_cache is None else star_cache
        self.placeholders = {js.actor_key(p) for p in js.PLACEHOLDER_ACTORS} | extra

    def is_placeholder(self, name):
        return js.is_placeholder_actor(name, self.placeholders)

    def name(self, name):
        """Decision for one name (None if it is a placeholder); unchanged names
        (also width-only differences) are returned byte for byte."""
        if self.is_placeholder(name):
            return None
        new = js.resolve_actor_name(name, aliases=self.aliases, star_cache=self.star_cache, existing=None)
        return name if not new or _same_spelling(new, name) else new

    def names(self, names):
        out = []
        for n in names:
            m = self.name(n)
            if m and js.actor_key(m) not in {js.actor_key(x) for x in out}:
                out.append(m)
        return out


def target_folder(mapper: Mapper, folder: str, movie: Path, root: Path) -> str:
    """Destination actress folder; returns ``folder`` itself when nothing changes.

    Unchanged names are kept byte for byte (no width normalisation, no length
    cap), so only folders with an actual star/alias/placeholder/'(2)' change move.
    """
    base = js._ACTOR_DUP_SUFFIX_RE.sub("", folder)
    if base in js.SPECIAL_ACTOR_FOLDERS:
        return base
    parts = [p for p in base.split(",") if p.strip()]
    if all(mapper.is_placeholder(p) for p in parts):
        # 佚名-style folder: file by what the movie's NFO says, like a scrape would.
        return js.actor_folder_name(js.canonical_actor_names(nfo_actors(movie), root, star_cache=mapper.star_cache))
    mapped, changed = [], base != folder
    for part in parts:
        new = mapper.name(part)
        if new != part:
            changed = True
        if new is None:
            continue
        if js.actor_key(new) in {js.actor_key(x) for x in mapped}:
            changed = True
            continue
        mapped.append(new)
    if not changed:
        return folder
    if not mapped:
        return "未知女优"
    if len(mapped) == 1 and mapped[0] == base:
        return js._UNSAFE_NAME_RE.sub("", base)  # 'X (2)' -> 'X' verbatim, never truncated
    return js.actor_folder_name(mapped)


def undecided_groups(root: Path, mapper: Mapper, names_in_nfos: collections.Counter):
    """Same-looking names with no alias decision (reported only)."""
    pool = collections.Counter(names_in_nfos)
    for d in root.iterdir():
        if d.is_dir():
            for part in js._ACTOR_DUP_SUFFIX_RE.sub("", d.name).split(","):
                pool[part] += 0
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_key = collections.defaultdict(set)
    for n in pool:
        if not n or n in js.SPECIAL_ACTOR_FOLDERS or mapper.is_placeholder(n):
            continue
        main, alts = js.split_actor_aliases(n)
        for k in {js.actor_key(n), js.actor_key(main), *(js.actor_key(a) for a in alts)}:
            by_key[k].add(n)
    for names in by_key.values():
        names = sorted(names)
        for other in names[1:]:
            parent[find(names[0])] = find(other)
    groups = collections.defaultdict(set)
    for n in pool:
        if n in parent:
            groups[find(n)].add(n)
    out = []
    for g in groups.values():
        if len(g) > 1 and len({mapper.name(n) for n in g}) > 1:
            out.append(sorted(g, key=lambda n: -pool[n]))
    return out


def rewrite_nfo_text(text: str, mapper: Mapper) -> str:
    def drop(m):
        return "" if mapper.is_placeholder(html.unescape(m.group(1)).strip()) else m.group(0)

    text = ACTOR_BLOCK_RE.sub(drop, text)

    def rename(m):
        old = html.unescape(m.group(2)).strip()
        new = mapper.name(old)
        return f"{m.group(1)}{escape(new)}{m.group(3)}" if new and new != old else m.group(0)

    return ACTOR_NAME_RE.sub(rename, text)


def _sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _nearest_existing(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def build_plan(root: Path, mapper: Mapper | None = None):
    mapper = mapper or Mapper()
    moves, conflicts, loose = [], [], []
    names_in_nfos = collections.Counter()
    nfo_edits, problems = [], []
    planned_dest = set()
    for top in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        for movie in movie_dirs(top):
            dest_top = target_folder(mapper, top.name, movie, root)
            if dest_top == top.name:
                continue
            dest = root / dest_top / movie.relative_to(top)
            if dest.exists() or str(dest) in planned_dest:
                conflicts.append((str(movie), str(dest)))
                continue
            planned_dest.add(str(dest))
            moves.append((str(movie), str(dest)))
            if not os.access(movie.parent, os.W_OK) or not os.access(_nearest_existing(dest.parent), os.W_OK):
                problems.append({"path": str(movie), "reason": "move: source or destination parent not writable"})
    for top in sorted({Path(src).relative_to(root).parts[0] for src, _ in moves}):
        loose += [str(f) for f in (root / top).iterdir() if not f.is_dir()]
    for nfo in root.rglob("*.nfo"):
        if "extrafanart" in nfo.parts:
            continue
        try:
            text = nfo.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append({"path": str(nfo), "reason": f"nfo unreadable: {exc}"})
            continue
        for m in ACTOR_NAME_RE.finditer(text):
            names_in_nfos[html.unescape(m.group(2)).strip()] += 1
        new = rewrite_nfo_text(text, mapper)
        if new == text:
            continue
        try:
            ET.fromstring(text.encode("utf-8"))
            ET.fromstring(new.encode("utf-8"))
        except ET.ParseError as exc:
            problems.append({"path": str(nfo), "reason": f"nfo is not valid XML, left alone: {exc}"})
            continue
        if not os.access(nfo, os.W_OK) or not os.access(nfo.parent, os.W_OK):
            problems.append({"path": str(nfo), "reason": "nfo or its folder not writable, left alone"})
            continue
        nfo_edits.append(str(nfo))
    return {"moves": moves, "conflicts": conflicts, "loose_files": loose, "nfo_edits": nfo_edits,
            "problems": problems, "undecided": undecided_groups(root, mapper, names_in_nfos)}


def apply_plan(root: Path, plan: dict, log_dir: Path, mapper: Mapper | None = None):
    mapper = mapper or Mapper()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = log_dir / f"actor_merge_{stamp}.jsonl"
    backup = log_dir / f"actor_merge_{stamp}_nfo_backup"
    root_dev = os.stat(root).st_dev
    done = {"moved": 0, "nfo": 0, "rmdir": 0, "skipped": [], "errors": []}
    with open(log_path, "a", encoding="utf-8") as log:
        def record(**entry):
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")
            log.flush()

        def error(stage, path, exc):
            reason = f"{type(exc).__name__}: {exc}"
            done["errors"].append({"stage": stage, "path": path, "reason": reason})
            record(op="error", stage=stage, path=path, reason=reason)

        record(op="start", root=str(root), backup=str(backup))
        try:
            # NFOs first (paths still at the source), then moves.
            for nfo in plan["nfo_edits"]:
                p = Path(nfo)
                tmp = p.with_name(p.name + ".tmp-merge")
                try:
                    text = p.read_text(encoding="utf-8")
                    new = rewrite_nfo_text(text, mapper)
                    if new == text:
                        continue
                    data = new.encode("utf-8")
                    ET.fromstring(data)  # must stay valid XML
                    saved = backup / p.relative_to(root)
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, saved)
                    tmp.write_bytes(data)
                    shutil.copymode(p, tmp)
                    os.replace(tmp, p)
                    record(op="nfo", path=nfo, backup=str(saved), sha256=hashlib.sha256(data).hexdigest())
                    done["nfo"] += 1
                except Exception as exc:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    error("nfo", nfo, exc)
            for src, dst in plan["moves"]:
                s, d = Path(src), Path(dst)
                created = []
                try:
                    if not s.is_dir() or d.exists() or os.lstat(s).st_dev != root_dev:
                        done["skipped"].append(src)
                        record(op="skip", src=src, dst=dst, reason="source missing, destination exists or other filesystem")
                        continue
                    parent = d.parent
                    while not parent.exists():
                        created.append(parent)
                        parent = parent.parent
                    for c in reversed(created):
                        c.mkdir()
                        record(op="mkdir", path=str(c))
                    os.rename(s, d)
                    record(op="move", src=src, dst=dst)
                    done["moved"] += 1
                except Exception as exc:
                    for c in created:  # deepest first; only if still empty
                        try:
                            c.rmdir()
                        except OSError:
                            break
                    error("move", src, exc)
            # Remove only directories that are now empty (never files).
            sources = sorted({Path(src).parent for src, _ in plan["moves"]}, key=lambda p: -len(p.parts))
            for d in sources:
                try:
                    while d != root and d.is_dir() and not any(d.iterdir()):
                        d.rmdir()
                        record(op="rmdir", path=str(d))
                        done["rmdir"] += 1
                        d = d.parent
                except Exception as exc:
                    error("rmdir", str(d), exc)
        finally:
            record(op="end", moved=done["moved"], nfo=done["nfo"], rmdir=done["rmdir"],
                   skipped=len(done["skipped"]), errors=len(done["errors"]))
    return log_path, done


def _inside(path: str, folder: str) -> bool:
    try:
        Path(path).relative_to(folder)
        return True
    except ValueError:
        return False


def undo(log_path: Path, legacy_nfo: bool = False):
    """Revert one applied run. Returns a summary dict (also printed)."""
    with open(log_path, encoding="utf-8") as f:
        entries = [json.loads(l) for l in f if l.strip()]
    summary = {"moves_reverted": 0, "nfo_restored": 0, "skipped": [], "failed": []}
    reverted, not_reverted = set(), set()

    def skip(e, reason):
        summary["skipped"].append({"op": e.get("op"), "path": e.get("path") or e.get("src"), "reason": reason})

    for e in reversed(entries):
        op = e.get("op")
        try:
            if op == "rmdir":
                Path(e["path"]).mkdir(exist_ok=True)
            elif op == "move":
                if Path(e["dst"]).exists() and not Path(e["src"]).exists():
                    Path(e["src"]).parent.mkdir(parents=True, exist_ok=True)
                    os.rename(e["dst"], e["src"])
                    reverted.add(e["src"])
                    summary["moves_reverted"] += 1
                else:
                    not_reverted.add(e["src"])
                    skip(e, "destination missing or source path occupied")
            elif op == "mkdir":
                try:
                    Path(e["path"]).rmdir()
                except OSError:
                    pass
            elif op == "nfo":
                path = e["path"]
                if any(_inside(path, src) for src in not_reverted):
                    skip(e, "its movie folder was not moved back")
                    continue
                if not Path(path).is_file():
                    skip(e, "NFO missing at its original path")
                    continue
                if not Path(e["backup"]).is_file():
                    skip(e, "backup missing")
                    continue
                logged = e.get("sha256")
                if not logged and not legacy_nfo:
                    skip(e, "no hash logged (old log); rerun with --legacy-nfo to restore anyway")
                    continue
                if logged and _sha256(path) != logged:
                    skip(e, "NFO changed since apply")
                    continue
                shutil.copy2(e["backup"], path)
                summary["nfo_restored"] += 1
        except Exception as exc:
            if op == "move":
                not_reverted.add(e.get("src"))
            summary["failed"].append({"op": op, "path": e.get("path") or e.get("src"),
                                      "reason": f"{type(exc).__name__}: {exc}"})
    print(f"undone: {log_path}")
    print(f"  moves reverted: {summary['moves_reverted']}, NFOs restored: {summary['nfo_restored']}")
    print(f"  skipped: {len(summary['skipped'])}, failed: {len(summary['failed'])}")
    for item in summary["skipped"] + summary["failed"]:
        print(f"    {item['op']}: {item['path']}  ({item['reason']})")
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="/downloads/JAV_Sorted")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo")
    ap.add_argument("--legacy-nfo", action="store_true",
                    help="with --undo: also restore NFOs from old logs that have no hash")
    ap.add_argument("--log-dir", default=os.environ.get("DATA_DIR", "/app/data"))
    args = ap.parse_args(argv)
    if args.undo:
        return undo(Path(args.undo), legacy_nfo=args.legacy_nfo)
    root = Path(args.root)
    mapper = Mapper()
    plan = build_plan(root, mapper)
    by_source = collections.Counter(Path(s).relative_to(root).parts[0] for s, _ in plan["moves"])
    print(f"aliases file: {js.ACTOR_ALIASES_FILE}")
    print(f"JavLibrary star cache: {js.JAVLIBRARY_STARS_FILE} ({sum(1 for v in mapper.star_cache.values() if isinstance(v, dict) and v.get('id'))} names)")
    print(f"movies to move: {len(plan['moves'])}")
    for src_top, n in sorted(by_source.items()):
        targets = sorted({Path(d).relative_to(root).parts[0] for s, d in plan["moves"] if Path(s).relative_to(root).parts[0] == src_top})
        print(f"  {src_top}  ({n})  ->  {', '.join(targets)}")
    print(f"NFO files to rewrite: {len(plan['nfo_edits'])}")
    print(f"conflicts (destination exists, left in place): {len(plan['conflicts'])}")
    for s, d in plan["conflicts"]:
        print(f"  {s}  =>  {d}")
    print(f"problems found up front: {len(plan['problems'])}")
    for item in plan["problems"]:
        print(f"  {item['path']}: {item['reason']}")
    if plan["loose_files"]:
        print(f"loose files in merged folders (kept): {plan['loose_files'][:20]}")
    print(f"same-looking names without a decision (untouched): {len(plan['undecided'])}")
    for g in plan["undecided"]:
        print("  " + " | ".join(g))
    if args.apply:
        log_path, done = apply_plan(root, plan, Path(args.log_dir), mapper)
        print(f"applied: {done['moved']} moved, {done['nfo']} NFOs rewritten, {done['rmdir']} empty dirs removed, "
              f"skipped {len(done['skipped'])}, errors {len(done['errors'])}")
        for item in done["errors"]:
            print(f"  error {item['stage']}: {item['path']}  ({item['reason']})")
        print(f"log (for --undo): {log_path}")
    else:
        print("dry run only; add --apply to execute")


if __name__ == "__main__":
    main()

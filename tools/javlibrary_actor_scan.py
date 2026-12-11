"""Check actress folder names in JAV_Sorted against JavLibrary (read-only).

Run inside the JavMaster container (paths are container paths):

    python tools/javlibrary_actor_scan.py               # scan (resumes where it stopped)
    python tools/javlibrary_actor_scan.py --limit 50    # at most 50 folders this run
    python tools/javlibrary_actor_scan.py --rescan      # ignore earlier results
    python tools/javlibrary_actor_scan.py --report      # print the summary only (no network)

For every top-level single-actress folder (comma folders, 未知女优/多人作品,
placeholder folders such as 佚名 and 'X (2)' copies are skipped) up to two
sub-folder names that parse as movie codes are looked up on JavLibrary's
Japanese detail page (same session, per-host pacing and FlareSolverr as the
scraper). The cast is compared with the folder name:

* same       - the folder already carries the JavLibrary name;
* match      - the folder name (or one of its parenthesised parts) is a cast
               star's name/alias by key -> rename proposal to the JavLibrary
               name; the folder name is added to the JavLibrary star cache so
               ``tools/merge_actor_folders.py`` and future scrapes use it;
* uncertain  - no key match, but the work has exactly one cast star: that name
               is only SUGGESTED (never cached or applied automatically);
* not_found  - blocked / no page / no cast / no code sub-folders.

The library is never modified. Progress and results are saved after every
folder in DATA_DIR/javlibrary_actor_scan.json (merged into the fresh file), so
an interrupted run continues where it stopped. Afterwards run
``python tools/merge_actor_folders.py`` (dry run) to see the resulting moves;
add manual decisions for 'uncertain' folders to actor_aliases.json.
"""
import argparse
import asyncio
import collections
import contextlib
import json
import os
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import jav_scraper as js  # noqa: E402

DEFAULT_ROOT = "/downloads/JAV_Sorted"
DEFAULT_STATE = os.path.join(os.environ.get("DATA_DIR", "/app/data"), "javlibrary_actor_scan.json")
CODES_PER_FOLDER = 2
CLASSES = ("match", "same", "uncertain", "not_found")


# ---------------------------------------------------------------------------
# Library side (read-only)
# ---------------------------------------------------------------------------
def candidate_folders(root: Path) -> list[str]:
    placeholders = js.actor_placeholder_keys()
    out = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.is_symlink():
            continue
        name = entry.name
        if not js.is_single_actor_folder(name) or js.is_placeholder_actor(name, placeholders):
            continue
        out.append(name)
    return out


def folder_codes(folder: Path, limit: int = CODES_PER_FOLDER) -> list[str]:
    codes = []
    try:
        children = sorted(p.name for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []
    for name in children:
        code = js.extract_movie_code(name)
        if code and code not in codes:
            codes.append(code)
        if len(codes) >= limit:
            break
    return codes


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def _keys(name: str) -> set:
    """Comparison keys under both key functions (width, spaces, kanji variants)."""
    return {k for k in (js._name_key(name), js.actor_key(name)) if k}


def folder_keys(folder: str) -> set:
    """The full folder name and its parenthesised parts (never a bare main part
    of 'X(Y)', which may be a role name)."""
    keys = _keys(folder)
    text = unicodedata.normalize("NFKC", folder)
    if js._ACTOR_PAREN_RE.search(text):
        for part in js.split_actor_aliases(folder)[1]:
            keys |= _keys(part)
    return keys


def star_keys(star: dict) -> set:
    keys = set()
    for n in [star.get("name") or "", *(star.get("aliases") or [])]:
        keys |= _keys(n)
        if js._ACTOR_PAREN_RE.search(unicodedata.normalize("NFKC", n)):
            main, alts = js.split_actor_aliases(n)
            for part in [main, *alts]:
                keys |= _keys(part)
    return keys


def classify(folder: str, casts: list[tuple[str, list[dict] | None, str]]) -> dict:
    """casts: [(code, stars or None, reason)] -> result dict (without timestamps)."""
    fkeys = folder_keys(folder)
    for code, stars, _ in casts:
        for star in stars or []:
            if fkeys & star_keys(star):
                name = star["name"]
                same = unicodedata.normalize("NFKC", name).strip() == unicodedata.normalize("NFKC", folder).strip()
                return {"status": "same" if same else "match", "javlibrary_name": name, "star_id": star.get("id"),
                        "star_aliases": star.get("aliases") or [], "code": code}
    singles = [(code, stars[0]) for code, stars, _ in casts if stars and len(stars) == 1]
    if singles:
        code, star = singles[0]
        agree = len({s["id"] for _, s in singles}) == 1 and len(singles) > 1
        return {"status": "uncertain", "suggested_name": star["name"], "star_id": star.get("id"), "code": code,
                "agreeing_works": len(singles) if agree else 1}
    with_cast = [(code, stars) for code, stars, _ in casts if stars]
    if with_cast:
        return {"status": "uncertain", "suggested_name": "", "code": with_cast[0][0],
                "cast": [s["name"] for s in with_cast[0][1]], "reason": "no cast star matches the folder name"}
    reasons = "; ".join(f"{code}: {reason}" for code, _, reason in casts) or "no code sub-folders"
    return {"status": "not_found", "reason": reasons}


# ---------------------------------------------------------------------------
# State file (merge into fresh data after every folder)
# ---------------------------------------------------------------------------
def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("folders", {})
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "folders": {}}


def _write_atomic(path: str, data: dict) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".javlibrary_actor_scan.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def save_result(path: str, root: str, folder: str, result: dict) -> None:
    data = load_state(path)  # fresh copy: never save a snapshot from before the network call
    data["version"] = 1
    data["root"] = root
    data["updated_at"] = int(time.time())
    data["folders"][folder] = result
    _write_atomic(path, data)


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------
async def scan_folder(session, root: Path, folder: str) -> dict:
    codes = folder_codes(root / folder)
    casts = []
    for code in codes:
        stars, reason = await js.javlibrary_cast_lookup(session, code)
        casts.append((code, stars, reason))
        result = classify(folder, casts)
        if result["status"] in ("match", "same"):
            break
    result = classify(folder, casts)
    result["codes"] = codes
    result["scanned_at"] = int(time.time())
    return result


def _cache_star(folder: str, result: dict) -> None:
    if result.get("status") not in ("match", "same") or not result.get("star_id"):
        return
    star = {"id": result["star_id"], "name": result["javlibrary_name"], "aliases": result.get("star_aliases") or []}
    entries = js.star_cache_entries_for_cast([star])
    entries[js._name_key(folder)] = js._star_entry(star)
    js._update_star_cache(entries)


def _open_session():
    if js._HAS_CURL_CFFI:
        return js._CurlAsyncSession()
    import aiohttp
    return aiohttp.ClientSession()


async def scan(root: Path, state_path: str, limit: int = 0, rescan: bool = False,
               retry_not_found: bool = False, session=None, log=print) -> dict:
    done = {} if rescan else load_state(state_path).get("folders", {})
    todo = []
    for folder in candidate_folders(root):
        prev = done.get(folder)
        if prev and not (retry_not_found and prev.get("status") == "not_found"):
            continue
        todo.append(folder)
    if limit and limit > 0:
        todo = todo[:limit]
    log(f"folders to scan this run: {len(todo)}")

    async def run(sess):
        for i, folder in enumerate(todo, 1):
            try:
                result = await scan_folder(sess, root, folder)
            except Exception as exc:  # one bad folder never stops the scan
                result = {"status": "not_found", "reason": f"error: {type(exc).__name__}: {exc}"[:200],
                          "scanned_at": int(time.time())}
            save_result(state_path, str(root), folder, result)
            try:
                _cache_star(folder, result)
            except Exception as exc:
                log(f"  star cache not updated for {folder}: {exc}")
            target = result.get("javlibrary_name") or result.get("suggested_name") or result.get("reason", "")
            log(f"[{i}/{len(todo)}] {result['status']:9} {folder} -> {target}")

    if session is not None:
        await run(session)
    else:
        async with _open_session() as sess:
            await run(sess)
    return load_state(state_path)


def summary(state: dict, root: Path | None = None) -> dict:
    present = set(candidate_folders(root)) if root and root.is_dir() else None
    folders = {k: v for k, v in state.get("folders", {}).items() if present is None or k in present}
    counts = collections.Counter(v.get("status") for v in folders.values())
    renames = sorted((k, v["javlibrary_name"]) for k, v in folders.items() if v.get("status") == "match")
    uncertain = sorted((k, v.get("suggested_name") or "", v.get("code") or "") for k, v in folders.items()
                       if v.get("status") == "uncertain")
    return {"counts": {c: counts.get(c, 0) for c in CLASSES}, "renames": renames, "uncertain": uncertain,
            "remaining": len(present - set(folders)) if present is not None else None}


def print_summary(state: dict, root: Path) -> None:
    s = summary(state, root)
    print("summary: " + ", ".join(f"{c} {n}" for c, n in s["counts"].items())
          + (f", not scanned yet {s['remaining']}" if s["remaining"] is not None else ""))
    print(f"proposed renames to the JavLibrary name ({len(s['renames'])}):")
    for old, new in s["renames"]:
        print(f"  {old}  ->  {new}")
    print(f"uncertain, NOT applied (one-star works; add to actor_aliases.json if right) ({len(s['uncertain'])}):")
    for old, new, code in s["uncertain"]:
        print(f"  {old}  ?->  {new or '(several cast stars)'}  [{code}]")
    print(f"star cache: {js.JAVLIBRARY_STARS_FILE}; next: python tools/merge_actor_folders.py (dry run)")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--limit", type=int, default=0, help="scan at most N folders this run (0 = all)")
    ap.add_argument("--rescan", action="store_true", help="ignore earlier results and scan every folder again")
    ap.add_argument("--retry-not-found", action="store_true", help="scan earlier not_found folders again")
    ap.add_argument("--report", action="store_true", help="only print the summary of saved results")
    ap.add_argument("--state", default=DEFAULT_STATE)
    args = ap.parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        ap.error(f"root not found: {root}")
    print(f"root: {root}\nstate: {args.state}")
    if args.report:
        state = load_state(args.state)
    else:
        state = asyncio.run(scan(root, args.state, args.limit, args.rescan, args.retry_not_found))
    print_summary(state, root)


if __name__ == "__main__":
    main()

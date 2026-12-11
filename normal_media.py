"""Conservative normal-film/TV planning, non-destructive import, and safe move.

No network, downloader calls, or third-party dependencies. Sources are supplied
explicitly by the caller; never recursively discovered. See public functions.

Safety/portability contract:
* POSIX/Linux; output_root must already exist and must not be a source root.
  When raw downloads live in /shows, allow their exact task directories (not
  /shows itself). Exact single-file source roots are also accepted for loose
  files directly in a library root. Outputs may be sibling canonical folders.
* Only explicit single-episode SxxExx/1x02, or E02 within a named season, is
  accepted. Multi-episode files, absolute anime numbering and unnamed specials
  require caller/user disambiguation. No video-size threshold except nonempty.
* Subtitles must be explicitly supplied, in the video's directory, with its
  exact stem plus optional dot-separated language/flags. No source discovery.
* NFOs are bounded UTF-8 XML without DTDs/entities. Compatible series NFOs are
  preserved byte-for-byte; other existing NFOs must be equivalent (same root
  kind, provider identity and season/episode) and are never overwritten.
* Series folders are reused by tvshow.nfo, [tmdbid-X]-style folder tags or a
  Jellyfin library path; existing Season N / S0N / Specials folders are reused.
* Atomic publication requires hardlinks within the destination filesystem,
  even when the source requires copy fallback. Never use replacing rename.
* JPEG poster validation checks size and SOI/EOI magic, not full image decoding.
* execute_plan retains sources and rolls back newly created outputs by inode.
  move_plan verifies the complete publication before source finalization and
  never rolls back destinations after removing any source. It requires Linux
  renameat2(RENAME_NOREPLACE) and owner-controlled private staging directories.
  Content is verified once: a destination sharing the source inode needs no
  read; otherwise each source and destination is SHA-256 hashed at most once
  (a cross-filesystem copy hashes the source while copying). Later checks
  compare (dev, ino, size, mtime_ns) snapshots, so an owner who rewrites
  bytes and restores mtime is outside this guarantee.
* Empty created directories can remain after errors. SIGKILL/power loss can
  leave complete outputs and .normal-media-*.tmp files/directories, including
  captured source files requiring recovery, never a partial final media file.
  Pause source writers before moving. An owner/root can still edit shared
  hardlink contents or private staging; no advisory lock prevents that.
  Completion checks and exact authorization remain the caller's responsibility.
"""
from __future__ import annotations

import datetime
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

_VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".wmv", ".webm", ".mpg", ".mpeg"}
_SUBTITLE = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"}
# Downloader temporary suffixes. Only the real (last) suffix of a path
# component counts: "Dune.Part.Two.2024.mkv" is a complete video.
_INCOMPLETE = {".part", ".!qb", ".aria2", ".crdownload", ".tmp", ".gopeed"}
# Extras are recognised by a dedicated folder or a trailing stem token only;
# a title merely containing the word ("Trailer.Park.Boys") is main media.
_EXTRA_DIRS = {"sample", "samples", "trailer", "trailers", "extra", "extras", "featurette", "featurettes"}
_EXTRA_STEM = re.compile(r"(?i)(?:^|[ ._-])(?:sample|trailer|featurette|extra)s?$")
MAX_NFO_BYTES = 256 * 1024
MAX_POSTER_BYTES = 10 * 1024 * 1024


class ExecutionError(RuntimeError):
    """Apply failed; result records attempted counts and rollback outcomes."""

    def __init__(self, message, result):
        super().__init__(message)
        self.result = result


def _text(value, field, limit):
    if not isinstance(value, str) or len(value.encode("utf-8")) > limit:
        raise ValueError(f"Invalid/oversized {field}")
    if any(ord(c) < 32 and c not in "\t\n\r" or 0xD800 <= ord(c) <= 0xDFFF or ord(c) in {0xFFFE, 0xFFFF} for c in value):
        raise ValueError(f"Invalid XML character in {field}")
    return value


def _ids(values):
    if not isinstance(values, dict):
        raise ValueError("ProviderIds must be a dict")
    result = {}
    for key, value in values.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key.lower()):
            raise ValueError("Invalid provider name")
        key = key.lower()
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError("Invalid provider ID")
        value = str(value)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", value):
            raise ValueError("Invalid provider ID")
        if key in result and result[key] != value:
            raise ValueError("Conflicting provider IDs")
        result[key] = value
    return dict(sorted(result.items()))


NAME_LIMIT = 160
OVERVIEW_LIMIT = 100000


def _clip(value, limit):
    """Strip XML-invalid characters and cut to ``limit`` UTF-8 bytes."""
    if not isinstance(value, str):
        return ""
    value = "".join(c for c in value if not (ord(c) < 32 and c not in "\t\n\r" or 0xD800 <= ord(c) <= 0xDFFF
                                            or ord(c) in {0xFFFE, 0xFFFF}))
    data = value.encode("utf-8")
    return value if len(data) <= limit else data[:limit].decode("utf-8", "ignore")


def sanitize_episode_metadata(record):
    """Best-effort clean one library episode record for build_plan.

    Returns a record that passes strict episode validation, or None when the
    season/episode numbers are missing or out of range (skip it). Oversized
    Name/Overview are truncated, invalid provider IDs and dates dropped, so one
    odd library episode can never fail a whole series preview.
    """
    if not isinstance(record, dict):
        return None
    season, number = record.get("ParentIndexNumber"), record.get("IndexNumber")
    if type(season) is not int or type(number) is not int or not 0 <= season <= 99 or not 1 <= number <= 999:
        return None
    ids = {}
    raw_ids = record.get("ProviderIds")
    for key, value in (raw_ids.items() if isinstance(raw_ids, dict) else ()):
        try:
            name = next(iter(_ids({key: value})))
        except ValueError:
            continue
        if name not in {str(k).lower() for k in ids}:
            ids[key] = str(value)  # original key case; build_plan lowercases
    year = record.get("ProductionYear")
    if type(year) is not int or not 1800 <= year <= 2199:
        year = None
    premiere = record.get("PremiereDate") or None
    try:
        if premiere is not None:
            _text(premiere, "PremiereDate", 64)
            datetime.date.fromisoformat(premiere[:10])
    except (ValueError, TypeError):
        premiere = None
    return {"Name": _clip(record.get("Name") or "", NAME_LIMIT), "Overview": _clip(record.get("Overview") or "", OVERVIEW_LIMIT),
            "ProductionYear": year, "PremiereDate": premiere, "ParentIndexNumber": season,
            "IndexNumber": number, "ProviderIds": dict(sorted(ids.items()))}


def provider_match(left, right):
    """Shared series identity rule: (matched, conflicting provider names).

    When both sides carry a TMDB ID it alone decides; other differing IDs are
    reported as conflicts for a warning. Otherwise every common ID must agree.
    """
    left = {str(k).lower(): str(v) for k, v in (left or {}).items()}
    right = {str(k).lower(): str(v) for k, v in (right or {}).items()}
    common = sorted(left.keys() & right.keys())
    conflicts = [key for key in common if left[key] != right[key]]
    if "tmdb" in common:
        return left["tmdb"] == right["tmdb"], [key for key in conflicts if key != "tmdb"]
    return bool(common) and not conflicts, conflicts


def _metadata(value, episode=False):
    if not isinstance(value, dict):
        raise ValueError("metadata must be a dict")
    title = _text(value.get("Name") or ("" if episode else None), "Name", NAME_LIMIT)
    if not episode and not title.strip():
        raise ValueError("A metadata title is required")
    year = value.get("ProductionYear")
    if year is not None and (type(year) is not int or not 1800 <= year <= 2199):
        raise ValueError("Invalid ProductionYear")
    premiere = value.get("PremiereDate") or None
    if premiere is not None:
        premiere = _text(premiere, "PremiereDate", 64)
        try:
            datetime.date.fromisoformat(premiere[:10])
        except ValueError as exc:
            raise ValueError("Invalid PremiereDate") from exc
    result = {"Name": title, "ProductionYear": year, "ProviderIds": _ids(value.get("ProviderIds") or {}),
              "Overview": _text(value.get("Overview") or "", "Overview", OVERVIEW_LIMIT),
              "ImageUrl": _text(value.get("ImageUrl") or "", "ImageUrl", 8192), "PremiereDate": premiere}
    if episode:
        for key, low, high in (("ParentIndexNumber", 0, 99), ("IndexNumber", 1, 999)):
            number = value.get(key)
            if type(number) is not int or not low <= number <= high:
                raise ValueError(f"Invalid episode metadata {key}")
            result[key] = number
    else:
        episodes = value.get("Episodes") or []
        if not isinstance(episodes, list) or len(episodes) > 10000:
            raise ValueError("Invalid Episodes")
        result["Episodes"] = [_metadata(record, episode=True) for record in episodes]
        # Container paths of library Series folders that Jellyfin matched by
        # provider ID (mapped by the service). Candidates only: build_plan
        # still refuses paths outside output_root, raw release folders and
        # more than one distinct match.
        paths = value.get("SeriesPaths") or []
        if not isinstance(paths, list) or len(paths) > 20:
            raise ValueError("Invalid SeriesPaths")
        if paths:
            result["SeriesPaths"] = sorted({_path(path) for path in paths})
    return result


def _path(value):
    if (not isinstance(value, str) or not value.startswith("/") or value == "/"
            or any(c in value for c in ("\x00", "\\"))
            or any(p in {"", ".", ".."} or len(os.fsencode(p)) > 255 for p in value.split("/")[1:])
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"Expected a strict absolute non-root path: {value!r}")
    return value


@contextmanager
def _directory(path):
    """Open every component without following symlinks, not just the leaf."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in Path(path).parts[1:]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if isinstance(exc, FileNotFoundError):
                    raise
                raise ValueError(f"Unsafe/non-directory path component: {path}") from exc
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular(path):
    with _directory(str(Path(path).parent)) as parent:
        try:
            fd = os.open(Path(path).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                raise
            raise ValueError(f"Unsafe source/destination: {path}") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"Not a regular file: {path}")
            yield fd
        finally:
            os.close(fd)


def _validate_inputs(files, output_root, allowed_source_roots):
    _path(output_root)
    with _directory(output_root):
        pass
    if not isinstance(files, list) or not files or not isinstance(allowed_source_roots, list) or not allowed_source_roots:
        raise ValueError("Nonempty source files and allowed source roots are required")
    exact_files = set()
    for root in allowed_source_roots:
        _path(root)
        if root == output_root:
            raise ValueError("The output root cannot itself be an allowed source root")
        if Path(root).is_file():
            with _regular(root):
                pass
            exact_files.add(root)
        else:
            with _directory(root):
                pass
    for source in files:
        _path(source)
        if not any((source == root if root in exact_files else Path(source).is_relative_to(root) and source != root) for root in allowed_source_roots):
            raise ValueError(f"Source outside allowed roots: {source}")
        with _regular(source):
            pass


def _safe_name(title):
    title = re.sub(r'[<>:"/\\\\|?*\x00-\x1f]', "-", title)
    title = re.sub(r"\s+", " ", title).strip(" .-")
    if not title or title in {".", ".."}:
        raise ValueError("Empty or unsafe title")
    return title


def _read_small(path, limit=MAX_NFO_BYTES):
    with _regular(path) as fd:
        if os.fstat(fd).st_size > limit:
            raise ValueError(f"Oversized metadata file: {path}")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Oversized metadata file: {path}")
    return data


def _parse_nfo(data, strict=True):
    """Parse a bounded NFO. strict=False skips odd/conflicting provider IDs
    (third-party NFO savers) instead of rejecting the whole document."""
    if len(data) > MAX_NFO_BYTES:
        raise ValueError("Oversized NFO")
    try:
        text = data.decode("utf-8")
        if "\x00" in text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
            raise ValueError("NFO DTD/entities are forbidden")
        root = ET.fromstring(text)
    except (UnicodeError, ET.ParseError) as exc:
        raise ValueError("Invalid UTF-8/XML NFO") from exc
    ids = {}
    nodes = [(node.get("type", ""), node.text or "") for node in root.findall("uniqueid")]
    nodes += [(provider, node.text or "") for provider in ("tmdb", "tvdb", "imdb") for node in root.findall(provider + "id")]
    for provider, value in nodes:
        try:
            new = _ids({provider: value})
        except ValueError:
            if strict:
                raise
            continue
        if any(key in ids and ids[key] != val for key, val in new.items()):
            if strict:
                raise ValueError("Conflicting NFO IDs")
            continue
        ids.update(new)
    return text, root, ids


def _nfo_number(root, field):
    value = (root.findtext(field) or "").strip()
    return int(value) if re.fullmatch(r"\d{1,4}", value) else None


def _nfo_equivalent(existing, planned):
    """An existing NFO (e.g. rewritten by Jellyfin's NFO saver) is accepted
    instead of our planned bytes when it parses, has the same root kind,
    carries the planned provider identity and, for episodes, the same
    season/episode numbers. It is never overwritten."""
    try:
        _, old_root, old_ids = _parse_nfo(existing, strict=False)
        _, new_root, new_ids = _parse_nfo(planned)
    except ValueError:
        return False
    if old_root.tag != new_root.tag:
        return False
    if new_ids and not provider_match(new_ids, old_ids)[0]:
        return False
    if new_root.tag == "episodedetails":
        return all(_nfo_number(old_root, field) == _nfo_number(new_root, field) is not None
                   for field in ("season", "episode"))
    return True


def _document_matches(existing, data, category):
    return existing == data or (category == "metadata_written" and _nfo_equivalent(existing, data))


def _same_identity(left, right):
    common = left.keys() & right.keys()
    return bool(common) and all(left[key] == right[key] for key in common)


_FOLDER_ID = re.compile(r"(?i)[\[{](tmdb|tvdb|imdb)(?:id)?[-=]([a-z0-9][a-z0-9._-]{0,63})[\]}]")


def _folder_ids(name):
    """Jellyfin folder-name provider tags: [tmdbid-1] / [tvdbid-2] / {imdb-tt3}."""
    ids = {}
    for provider, value in _FOLDER_ID.findall(name):
        provider = provider.lower()
        if provider in ids and ids[provider] != value:
            return {}
        ids[provider] = value
    return ids


def _read_series_nfo(folder):
    """(text, tree, ids) for a valid tvshow.nfo, None when absent, False when
    present but unusable (never overwritten)."""
    try:
        text, tree, ids = _parse_nfo(_read_small(str(Path(folder) / "tvshow.nfo")))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False
    return (text, tree, ids) if tree.tag == "tvshow" else False


def _series_target(output_root, default, sources, ids, library_dirs=()):
    """Find the one canonical existing series folder for these provider IDs.

    Matches (a) a compatible tvshow.nfo, (b) [tmdbid-X]/[tvdbid-X]/[imdbid-X]
    folder-name tags and (c) library Series folders Jellyfin matched by
    provider ID (already mapped to container paths). Raw release folders are
    never canonical. More than one distinct match is refused; a new folder is
    used only when nothing matches. Returns (folder, nfo_text, nfo_tree,
    nfo_ids, warnings).
    """
    warnings = []
    found = {}
    root = Path(output_root)

    def raw(folder):
        name = Path(folder).name
        return (any(Path(source).is_relative_to(folder) for source in sources)
                or bool(_SEASON.search(name) or _EP.search(name)))

    with _directory(output_root) as fd:
        names = []
        for name in sorted(os.listdir(fd)):
            try:
                if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    names.append(name)
            except OSError:
                continue
    for name in names:
        folder = str(root / name)
        # Raw release directories are not canonical libraries, even if
        # Jellyfin has already saved a matching series NFO in them.
        if raw(folder):
            continue
        nfo = _read_series_nfo(folder)
        if nfo:
            existing_ids = nfo[2]
            matched, conflicts = provider_match(ids, existing_ids)
            common = ids.keys() & existing_ids.keys()
            if matched:
                found[folder] = nfo
                if conflicts:
                    warnings.append(f"Existing series {name}: same TMDB ID but different {', '.join(conflicts)} ID; matched by TMDB")
                continue
            if "tmdb" not in common and any(ids[key] == existing_ids[key] for key in common):
                raise ValueError(f"Contradictory provider IDs for existing series: {folder}")
            if common:
                continue  # its NFO identifies a different series
        name_ids = _folder_ids(name)
        if name_ids:
            matched, conflicts = provider_match(ids, name_ids)
            if matched:
                found[folder] = nfo or None
                if conflicts:
                    warnings.append(f"Existing series {name}: same TMDB ID but different {', '.join(conflicts)} ID in folder name; matched by TMDB")
    for path in library_dirs:
        candidate = Path(path)
        if not candidate.is_relative_to(root) or candidate == root:
            warnings.append(f"Jellyfin series folder outside the output root was not reused: {path}")
            continue
        if raw(path) or _RELEASE.search(candidate.name):
            warnings.append(f"Jellyfin series folder looks like a raw release folder; not reused: {path}")
            continue
        try:
            with _directory(path):
                pass
        except FileNotFoundError:
            warnings.append(f"Jellyfin series folder no longer exists; not reused: {path}")
            continue
        except ValueError:
            warnings.append(f"Unsafe Jellyfin series folder (symlink/non-directory); not reused: {path}")
            continue
        if path in found:
            continue
        nfo = _read_series_nfo(path)
        if nfo and not provider_match(ids, nfo[2])[0]:
            raise ValueError(f"Jellyfin series folder has a conflicting tvshow.nfo: {path}")
        found[path] = nfo or None
    if len(found) > 1:
        raise ValueError("Multiple series directories match the provider IDs: " + ", ".join(sorted(found)))
    if not found:
        return default, None, None, {}, warnings
    folder, nfo = next(iter(found.items()))
    return (folder, *nfo, warnings) if nfo else (folder, None, None, {}, warnings)


_SEASON_DIR = re.compile(r"(?i)^(?:season[ ._-]*(\d{1,3})|s(\d{1,3}))$")


def _season_number(name):
    if name.strip().lower() == "specials":
        return 0
    match = _SEASON_DIR.fullmatch(name.strip())
    return int(match[1] or match[2]) if match else None


def _season_dirs(output_dir):
    """Existing season subfolders of a reused series folder, by number."""
    found = {}
    try:
        with _directory(output_dir) as fd:
            for name in os.listdir(fd):
                number = _season_number(name)
                if number is None:
                    continue
                try:
                    if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                        found.setdefault(number, []).append(name)
                except OSError:
                    continue
    except FileNotFoundError:
        return {}
    return found


def _season_folder(existing, season):
    canonical = f"Season {season:02}"
    names = sorted(existing.get(season, []))
    if not names or canonical in names:
        return canonical
    if len(names) > 1:
        raise ValueError(f"Several existing folders for season {season}: {', '.join(names)}")
    return names[0]


def _nfo(tag, title, year, ids, overview="", season=None, episode=None, premiere=None):
    root = ET.Element(tag)
    ET.SubElement(root, "title").text = title
    if year is not None:
        ET.SubElement(root, "year").text = str(year)
    if overview:
        ET.SubElement(root, "plot").text = overview
    for key, value in sorted(ids.items()):
        ET.SubElement(root, "uniqueid", type=key, default="true" if key == "tmdb" else "false").text = value
    if season is not None:
        ET.SubElement(root, "season").text = str(season)
        ET.SubElement(root, "episode").text = str(episode)
    if premiere:
        ET.SubElement(root, "aired" if tag == "episodedetails" else "premiered").text = premiere[:10]
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _in_extras_dir(source, task_root, allowed_source_roots):
    """Samples/Trailers/Extras folder *inside* the task, not an ancestor.

    Only directory components below task_root count; without a task root,
    only components below the authorising directory roots (their common
    ancestor, so sibling 'Season 01' + 'Samples' authorisations still see
    'Samples'). A show literally named 'Extras' or a downloader category
    directory called 'extras' is therefore never mistaken for an extras
    folder. Files authorised as exact files have no task-owned directories.
    """
    path = Path(source)
    base = None
    if task_root is not None and path.is_relative_to(task_root) and path != Path(task_root):
        base = Path(task_root)
    else:
        dir_roots = [r for r in allowed_source_roots if r != source and not Path(r).is_file()]
        if any(path.is_relative_to(r) for r in dir_roots):
            base = Path(os.path.commonpath(dir_roots))
    if base is None:
        return False
    return any(part.lower() in _EXTRA_DIRS for part in path.relative_to(base).parts[:-1])


def build_plan(files: list[str], metadata: dict, kind: Literal["tv", "movie"],
               output_root: str, allowed_source_roots: list[str], task_root: str | None = None) -> dict:
    """Return a JSON-serializable plan without modifying filesystem data.

    Keep the complete returned dict for execute_plan/move_plan, including normalized
    metadata, roots, explicit source_files and source_state stat snapshots.
    Provider names are canonicalized to lowercase; their values are preserved.
    Optional Episodes uses Jellyfin ParentIndexNumber/IndexNumber and each
    episode's own ProviderIds. Missing episode records produce minimal NFOs
    and a warning, never a guessed plot or a series ID in an episode ID field.
    task_root is the downloader task's own top-level folder (e.g. a torrent's
    root directory). It never authorizes sources; move_plan only prunes empty
    directories strictly inside it, never task_root itself or anything above.
    Without task_root no source directory is ever removed.
    """
    if kind not in {"tv", "movie"}:
        raise ValueError("kind must be tv or movie")
    _validate_inputs(files, output_root, allowed_source_roots)
    metadata = _metadata(metadata)
    title = _safe_name(metadata["Name"])
    year = metadata.get("ProductionYear")
    ids = metadata["ProviderIds"]
    label = title + (f" ({year})" if year is not None else "")
    folder = label + (f" [tmdbid-{ids['tmdb']}]" if ids.get("tmdb") else "")
    output_dir = str(Path(output_root) / folder)
    existing_series = None
    warnings = []
    if kind == "tv":
        output_dir, existing_series, tree, old_ids, target_warnings = _series_target(
            output_root, output_dir, files, ids, metadata.get("SeriesPaths", []))
        warnings.extend(target_warnings)
        if tree is not None:
            title = _safe_name(_text(tree.findtext("title") or title, "existing title", 160))
            old_year = tree.findtext("year")
            if old_year and re.fullmatch(r"(?:18|19|20|21)\d{2}", old_year):
                year = int(old_year)
            ids = dict(sorted((old_ids | ids).items()))
    if any(Path(source).is_relative_to(output_dir) for source in files):
        raise ValueError("The output directory cannot be a source")
    if any(Path(output_dir).is_relative_to(root) for root in allowed_source_roots):
        raise ValueError("Output directory overlaps an allowed source root")
    if task_root is not None:
        _path(task_root)
        with _directory(task_root):
            pass
        if (Path(output_root).is_relative_to(task_root) or Path(output_dir).is_relative_to(task_root)
                or Path(task_root).is_relative_to(output_dir)):
            raise ValueError("The task root cannot contain or be inside the output directory")
    skipped = []
    eligible = []
    supplied = sorted(set(files))
    for source in supplied:
        if _incomplete(source, supplied):
            skipped.append({"source": source, "reason": "incomplete"})
        elif _EXTRA_STEM.search(Path(source).stem) or _in_extras_dir(source, task_root, allowed_source_roots):
            skipped.append({"source": source, "reason": "sample_or_trailer"})
        elif Path(source).suffix.lower() not in _VIDEO | _SUBTITLE:
            skipped.append({"source": source, "reason": "unsupported_extension"})
        else:
            eligible.append(source)
    videos = [f for f in eligible if Path(f).suffix.lower() in _VIDEO]
    if not videos or (kind == "movie" and len(videos) != 1):
        raise ValueError("Expected one movie main video or explicit TV episodes")
    planned = []
    nfos = [{"path": str(Path(output_dir) / ("tvshow.nfo" if kind == "tv" else "movie.nfo")),
             "content": _nfo("tvshow" if kind == "tv" else "movie", title, year, ids, metadata.get("Overview", ""), premiere=metadata.get("PremiereDate"))}]
    if existing_series is not None:
        if nfos[0]["content"] != existing_series:
            warnings.append("Preserved compatible existing series NFO; metadata enrichment was not overwritten")
        nfos[0]["content"] = existing_series
    try:
        existing = _read_small(nfos[0]["path"])
    except FileNotFoundError:
        pass
    else:
        if not _document_matches(existing, nfos[0]["content"].encode("utf-8"), "metadata_written"):
            raise ValueError(f"Conflicting existing NFO: {nfos[0]['path']}")
    seasons = _season_dirs(output_dir) if kind == "tv" else {}
    for video in videos:
        info = {"source": video}
        if kind == "tv":
            season, episode = _episode(video)
            info.update(season=season, episode=episode)
            target = Path(output_dir) / _season_folder(seasons, season) / f"{title} - S{season:02}E{episode:02}"
            records = [record for record in metadata.get("Episodes", [])
                       if record.get("ParentIndexNumber") == season and record.get("IndexNumber") == episode]
            if len(records) > 1:
                raise ValueError(f"Ambiguous episode metadata: S{season:02}E{episode:02}")
            record = records[0] if records else {}
            if not record:
                warnings.append(f"S{season:02}E{episode:02}: minimal episode NFO; refresh episode metadata in Jellyfin")
            episode_ids = {str(k).lower(): str(v) for k, v in record.get("ProviderIds", {}).items()}
            nfos.append({"path": str(target) + ".nfo", "content": _nfo("episodedetails", record.get("Name") or f"Episode {episode}", record.get("ProductionYear"), episode_ids, record.get("Overview", ""), season=season, episode=episode, premiere=record.get("PremiereDate"))})
        else:
            target = Path(output_dir) / label
        info["destination"] = str(target) + Path(video).suffix.lower()
        planned.append(info)
    for source in sorted(set(eligible) - set(videos)):
        if Path(source).suffix.lower() not in _SUBTITLE:
            continue
        matches = [item for item in planned if Path(item["source"]).suffix.lower() in _VIDEO
                   and Path(item["source"]).parent == Path(source).parent
                   and (Path(source).stem == Path(item["source"]).stem
                        or Path(source).stem.startswith(Path(item["source"]).stem + "."))]
        if len(matches) == 1:
            item = matches[0]
            tail = Path(source).name[len(Path(item["source"]).stem):]
            planned.append(dict(item, source=source, destination=str(Path(item["destination"]).with_suffix("")) + tail))
        else:
            skipped.append({"source": source, "reason": "unmatched_subtitle"})
    if len({f["destination"] for f in planned}) != len(planned):
        raise ValueError("Duplicate destination (multiple editions of one episode)")
    if kind == "tv" and len({(f["season"], f["episode"]) for f in planned if f["source"] in videos}) != len(videos):
        raise ValueError("Duplicate episode")
    snapshots = {}
    for item in planned:
        _path(item["destination"])
        with _regular(item["source"]) as fd:
            snapshots[item["source"]] = _snapshot(fd)
            if item["source"] in videos and not snapshots[item["source"]][2]:
                raise ValueError(f"Empty main video: {item['source']}")
    for item in nfos:
        _path(item["path"])
    return {"version": 1, "kind": kind, "title": title, "year": year, "provider_ids": ids,
            "output_root": output_root, "allowed_source_roots": sorted(set(allowed_source_roots)),
            "task_root": task_root,
            "metadata": metadata, "source_files": supplied, "source_state": snapshots,
            "output_dir": output_dir, "files": planned, "nfo": nfos, "skipped": sorted(skipped, key=lambda x: x["source"]), "warnings": warnings}


def _incomplete(source, supplied):
    """True only for a real downloader temp suffix or an aria2 control file."""
    if any(Path(part).suffix.lower() in _INCOMPLETE for part in Path(source).parts[1:]):
        return True
    if any(source + ext in supplied for ext in (".aria2", ".part", ".!qB", ".!qb")):
        return True
    return os.path.lexists(source + ".aria2")


def _snapshot(fd):
    state = os.fstat(fd)
    return [state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns]


def _files_equal(source, destination):
    try:
        with _regular(source) as src, _regular(destination) as dst:
            before_src, before_dst = _snapshot(src), _snapshot(dst)
            if before_src[:2] == before_dst[:2]:
                return True
            if before_src[2] != before_dst[2]:
                return False
            offset = 0
            while block := os.pread(src, 1024 * 1024, offset):
                if block != os.pread(dst, len(block), offset):
                    return False
                offset += len(block)
            return before_src == _snapshot(src) and before_dst == _snapshot(dst)
    except FileNotFoundError:
        return False


@contextmanager
def _target_parent(root_fd, root, destination, create=False):
    _path(destination)
    path = Path(destination)
    if not path.is_relative_to(root) or path == Path(root):
        raise ValueError("Destination escapes output root")
    fd = os.dup(root_fd)
    try:
        for part in path.relative_to(root).parts[:-1]:
            if create:
                try:
                    os.mkdir(part, mode=0o755, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if isinstance(exc, FileNotFoundError):
                    raise
                raise ValueError(f"Unsafe output directory: {destination}") from exc
            os.close(fd)
            fd = child
        yield fd, path.name
    finally:
        os.close(fd)


def _commit(parent_fd, temporary, name, created, destination):
    state = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISREG(state.st_mode):
        raise ValueError("Staged file was replaced")
    os.link(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
    created.append((destination, state.st_dev, state.st_ino))
    os.fsync(parent_fd)


def _publish_bytes(parent_fd, name, data, created, destination):
    temporary = ".normal-media-" + uuid.uuid4().hex + ".tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent_fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Same-filesystem hardlink is an atomic no-clobber commit, unlike rename.
        _commit(parent_fd, temporary, name, created, destination)
    finally:
        os.unlink(temporary, dir_fd=parent_fd)


def _publish_source(source, expected, parent_fd, name, created, destination, digests=None):
    temporary = ".normal-media-" + uuid.uuid4().hex + ".tmp"
    made_temporary = False
    try:
        with _regular(source) as src, _directory(str(Path(source).parent)) as src_parent:
            if _snapshot(src) != expected:
                raise ValueError(f"Source changed since planning: {source}")
            method = "linked"
            digest = None
            try:
                os.link(Path(source).name, temporary, src_dir_fd=src_parent, dst_dir_fd=parent_fd, follow_symlinks=False)
                made_temporary = True
            except OSError as exc:
                if exc.errno not in {errno.EXDEV, errno.EPERM, errno.EACCES, errno.EOPNOTSUPP, errno.EMLINK}:
                    raise
                method = "copied"
                # Hash the bytes while copying them, so a move never rereads
                # a cross-filesystem source just to verify the copy.
                digest = hashlib.sha256() if digests is not None else None
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent_fd)
                made_temporary = True
                with os.fdopen(fd, "wb") as stream:
                    offset = 0
                    while block := os.pread(src, 1024 * 1024, offset):
                        stream.write(block)
                        if digest is not None:
                            digest.update(block)
                        offset += len(block)
                    stream.flush()
                    os.fsync(stream.fileno())
                if offset != expected[2]:
                    raise OSError("Source size changed during copy")
            temp_state = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(temp_state.st_mode) or (method == "linked" and [temp_state.st_dev, temp_state.st_ino] != expected[:2]):
                raise ValueError("Source was replaced during hardlink")
            if temp_state.st_size != expected[2]:
                raise OSError("Incomplete staged media")
            if _snapshot(src) != expected:
                raise ValueError("Source changed during transfer")
            if digest is not None and digests is not None:
                digests[source] = digest.digest()  # stat unchanged across the whole read
            _commit(parent_fd, temporary, name, created, destination)
            return method
    finally:
        if made_temporary:
            os.unlink(temporary, dir_fd=parent_fd)


def _documents(plan, poster_bytes):
    documents = [(item["path"], item["content"].encode("utf-8"), "metadata_written") for item in plan["nfo"]]
    if poster_bytes is not None:
        documents.append((str(Path(plan["output_dir"]) / "poster.jpg"), poster_bytes, "poster_written"))
    return documents


def _existing_poster_wins(plan, poster_bytes):
    """An existing, different poster.jpg is kept (never overwritten) and the
    new poster is dropped instead of failing the whole import."""
    if poster_bytes is None:
        return None, False
    path = str(Path(plan["output_dir"]) / "poster.jpg")
    try:
        existing = _read_small(path, max(MAX_NFO_BYTES, len(poster_bytes)))
    except FileNotFoundError:
        return poster_bytes, False
    except ValueError:
        if not os.path.lexists(path):
            raise
        return None, True  # oversized/non-regular user poster: leave untouched
    return (poster_bytes, False) if existing == poster_bytes else (None, True)


def _preflight(plan, poster_bytes=None, move_state=None):
    """Check every destination before making even an output subdirectory."""
    for item in plan["files"]:
        try:
            with _regular(item["destination"]):
                pass
        except FileNotFoundError:
            continue
        equal = (_media_verified(plan, item, move_state)[0] if move_state is not None
                 else _files_equal(item["source"], item["destination"]))
        if not equal:
            raise ValueError(f"Conflicting existing media: {item['destination']}")
    for path, data, category in _documents(plan, poster_bytes):
        if category == "metadata_written":
            _parse_nfo(data)
        try:
            existing = _read_small(path, max(MAX_NFO_BYTES, len(data)))
        except FileNotFoundError:
            continue
        # An equivalent NFO (same kind, provider IDs, season/episode), e.g.
        # rewritten by Jellyfin after a partial move, does not block a retry.
        if not _document_matches(existing, data, category):
            raise ValueError(f"Conflicting existing metadata/poster: {path}")


def execute_plan(plan: dict, poster_bytes: bytes | None = None) -> dict:
    """Apply a freshly revalidated plan, retaining every source file.

    The caller must supply server-owned roots/files to build_plan. A plan is
    data, not an authorization token. The existing output-root directory is
    locked with flock, across both threads and processes on POSIX systems.

    Counts: linked/copied media (including supplied subtitles), existing files
    of any planned kind, metadata_written NFOs, poster_written, verified total,
    skipped count; also output_dir and warnings. Every successful destination
    is verified against its source or exact planned metadata. Validation and
    preflight conflicts raise ValueError (missing/I/O paths may raise OSError)
    before writes; apply failures raise ExecutionError with a result dict
    containing attempted counts, rolled_back and rollback_errors.
    """
    return _execute_plan(plan, poster_bytes, move=False)


def move_plan(plan: dict, poster_bytes: bytes | None = None) -> dict:
    """Publish and verify all outputs, then remove only planned source members.

    Unlike execute_plan, this explicitly finalizes sources. On any apply
    error, published destinations are retained and progress is reported in
    ExecutionError.result. The output-root lock spans the complete operation.

    Adds moved/source_removed (successfully unlinked videos AND subtitles),
    remaining_sources (planned members not finalized by this call, not a claim
    those paths still exist), source_cleanup_errors, and recovery_sources
    (captured files which could not be restored without replacing another
    entry). partial/destinations_preserved flag errors that retain outputs
    rather than risk removing a sole surviving copy. Existing publication
    counters retain execute_plan's attempted/verified-count meaning.

    Only empty directories strictly inside the plan's task_root (the task's
    own top-level folder) are pruned; task_root itself, shared save/category
    directories and library roots never are. Without task_root, or for
    exact-file authorization, nothing is pruned.
    directories_pruned and directory_cleanup_errors report this best-effort
    housekeeping separately; unrelated files/empty siblings are never scanned.
    An existing different poster.jpg is preserved (poster_preserved_existing
    plus a warning) rather than failing the import.
    NFO/poster outputs are verified once at the pre-removal barrier; later
    rewrites (Jellyfin realtime monitor / NFO saver) become warnings. Before
    each source removal only that member's media destination is rechecked.
    A completed move cannot be replayed with the old (now stale) source plan.
    Permission preflight is advisory; unsupported safe rename fails closed.
    """
    return _execute_plan(plan, poster_bytes, move=True)


def _execute_plan(plan, poster_bytes, *, move):
    if not isinstance(plan, dict):
        raise ValueError("Expected a build_plan result")
    if poster_bytes is not None and (not isinstance(poster_bytes, bytes) or not 5 <= len(poster_bytes) <= MAX_POSTER_BYTES
                                     or not poster_bytes.startswith(b"\xff\xd8\xff") or not poster_bytes.endswith(b"\xff\xd9")):
        raise ValueError("poster_bytes must be JPEG bytes (SOI/EOI magic), at most 10 MiB; no transcoding")
    plan = json.loads(json.dumps(plan))  # detach caller-owned mutable containers
    root = _path(plan.get("output_root"))
    with _directory(root) as root_fd:
        fcntl.flock(root_fd, fcntl.LOCK_EX)
        _root_unchanged(root, root_fd)
        try:
            fresh = build_plan(plan["source_files"], plan["metadata"], plan["kind"], root, plan["allowed_source_roots"],
                               task_root=plan.get("task_root"))
        except KeyError as exc:
            raise ValueError("Incomplete plan") from exc
        if fresh != plan:
            raise ValueError("Plan has been changed or is stale; build a new plan")
        poster_bytes, poster_kept = _existing_poster_wins(plan, poster_bytes)
        # Move verification caches: each source/destination byte is hashed at
        # most once per move, and never when destination and source share an
        # inode; later checks compare stat snapshots.
        move_state = {"digests": {}, "dest_digests": {}} if move else None
        _preflight(plan, poster_bytes, move_state)
        if move:
            _move_preflight(plan, poster_bytes, move_state)
        _root_unchanged(root, root_fd)
        result = {"output_dir": plan["output_dir"], "linked": 0, "copied": 0,
                  "existing": 0, "metadata_written": 0, "poster_written": 0,
                  "verified": 0, "skipped": len(plan["skipped"]), "warnings": plan["warnings"],
                  "poster_preserved_existing": poster_kept}
        if poster_kept:
            result["warnings"].append("Existing poster.jpg differs from the fetched poster; kept the existing poster unchanged")
        if move:
            result.update(moved=0, source_removed=0,
                          remaining_sources=[item["source"] for item in plan["files"]],
                          source_cleanup_errors=[], recovery_sources=[], partial=False,
                          destinations_preserved=False, directories_pruned=0,
                          directory_cleanup_errors=[])
        created = []
        try:
            _apply(plan, root_fd, result, created, poster_bytes, move_state)
            if move:
                _finalize_move(plan, root_fd, result, move_state, poster_bytes)
                _metadata_change_warnings(move_state, result)
                _prune_move_directories(move_state, result)
        except Exception as exc:
            result["rolled_back"] = 0
            result["rollback_errors"] = []
            if move:
                # Never remove published outputs on a failed move. Even a
                # source check immediately before rollback cannot prevent an
                # external remover from making this the sole surviving copy.
                # Keeping complete staged destinations is the safe failure mode.
                result["partial"] = bool(created or result["source_removed"] or result["recovery_sources"])
                result["destinations_preserved"] = True
                raise ExecutionError(f"Move incomplete; destinations preserved: {exc}", result) from exc
            result["verified"] = 0
            for path, device, inode in reversed(created):
                try:
                    with _target_parent(root_fd, root, path) as (parent, name):
                        state = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if (state.st_dev, state.st_ino) != (device, inode):
                            raise ValueError("Destination replaced externally; not removed")
                        os.unlink(name, dir_fd=parent)
                        result["rolled_back"] += 1
                        os.fsync(parent)
                except FileNotFoundError:
                    pass
                except Exception as cleanup:
                    result["rollback_errors"].append({"path": path, "error": str(cleanup)})
            raise ExecutionError(f"Import failed: {exc}; rolled back {result['rolled_back']} newly created files; rollback errors: {result['rollback_errors']}", result) from exc
        return result


def _move_preflight(plan, poster_bytes, move_state):
    sources = {item["source"]: item["destination"] for item in plan["files"]}
    source_ids = {}
    move_state.update(parents={}, directories={})
    for source in sources:
        identity = tuple(plan["source_state"][source][:2])
        if identity in source_ids:
            raise ValueError(f"Source aliases another planned source: {source}")
        source_ids[identity] = source
        with _directory(str(Path(source).parent)) as parent, _regular(source) as fd:
            # access() is advisory (ACLs/readonly mounts may still change).
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=parent, effective_ids=True):
                raise PermissionError(f"Source parent is not writable/searchable: {source}")
            directory_state = os.fstat(parent)
            if (directory_state.st_mode & stat.S_ISVTX and os.geteuid() not in
                    {0, directory_state.st_uid, os.fstat(fd).st_uid}):
                raise PermissionError(f"Sticky source parent forbids removal: {source}")
            move_state["parents"][source] = _snapshot(parent)[:2]
            if _snapshot(fd) != plan["source_state"][source]:
                raise ValueError(f"Source changed since planning: {source}")
        if source not in plan["allowed_source_roots"] and plan.get("task_root") is not None:
            # Prune only strictly inside the task's own folder: never the task
            # root, a shared save/category directory or a library root.
            task_root = Path(plan["task_root"])
            directory = Path(source).parent
            while directory != task_root and directory.is_relative_to(task_root):
                if directory == Path(plan["output_root"]) or Path(plan["output_root"]).is_relative_to(directory):
                    break
                with _directory(str(directory)) as fd:
                    move_state["directories"][str(directory)] = _snapshot(fd)[:2]
                directory = directory.parent
    outputs = list(sources.values()) + [path for path, _, _ in _documents(plan, poster_bytes)]
    for destination in outputs:
        if destination in sources:
            raise ValueError(f"Source aliases an output path: {destination}")
        try:
            with _regular(destination) as fd:
                owner = source_ids.get(tuple(_snapshot(fd)[:2]))
        except FileNotFoundError:
            continue
        if owner is not None:
            if sources[owner] != destination:
                raise ValueError(f"Source aliases another output: {owner} -> {destination}")
            with _directory(str(Path(destination).parent)) as parent:
                if (Path(owner).name == Path(destination).name
                        and _snapshot(parent)[:2] == move_state["parents"][owner]):
                    raise ValueError(f"Source and destination are the same directory entry: {owner}")
    move_state["source_ids"] = source_ids
    return move_state


def _digest(fd, expected):
    if _snapshot(fd) != expected:
        raise ValueError("File identity/stat changed before verification")
    digest = hashlib.sha256()
    offset = 0
    while block := os.pread(fd, 1024 * 1024, offset):
        digest.update(block)
        offset += len(block)
    if _snapshot(fd) != expected or offset != expected[2]:
        raise ValueError("File changed during content verification")
    return digest.digest()


def _source_digest(plan, source, move_state):
    """SHA-256 of a source at its planned stat snapshot, computed at most once
    per move (or taken from the copy that already read every byte)."""
    expected = plan["source_state"][source]
    with _regular(source) as fd:
        if _snapshot(fd) != expected:
            raise ValueError(f"Source changed since planning: {source}")
        digest = move_state["digests"].get(source)
        if digest is None:
            digest = move_state["digests"][source] = _digest(fd, expected)
    return digest


def _media_verified(plan, item, move_state):
    """(equal, destination snapshot): destination is the source's own inode
    at its planned snapshot (hardlink: no content read), or has the same
    size and SHA-256. Each destination snapshot is hashed at most once."""
    source, destination = item["source"], item["destination"]
    expected = plan["source_state"][source]
    try:
        with _regular(destination) as fd:
            actual = _snapshot(fd)
            if actual[:2] == expected[:2]:
                return actual == expected, actual
            if actual[2] != expected[2]:
                return False, actual
            key = (destination, tuple(actual))
            digest = move_state["dest_digests"].get(key)
            if digest is None:
                digest = move_state["dest_digests"][key] = _digest(fd, actual)
    except FileNotFoundError:
        return False, None
    return digest == _source_digest(plan, source, move_state), actual


def _check_move_source(plan, source, move_state):
    # Stat snapshot only: the content was verified once (hash or same inode);
    # (dev, ino, size, mtime_ns) proves it is the same unchanged file.
    with _regular(source) as fd, _directory(str(Path(source).parent)) as parent:
        if (_snapshot(parent)[:2] != move_state["parents"][source]
                or _snapshot(fd) != plan["source_state"][source]):
            raise ValueError(f"Source parent/content changed before removal: {source}")


def _verify_move_barrier(plan, root_fd, move_state, poster_bytes):
    """The single full verification before the first source removal: every
    media destination equals its source, every NFO/poster is in place."""
    _root_unchanged(plan["output_root"], root_fd)
    for item in plan["files"]:
        _check_move_source(plan, item["source"], move_state)
    outputs = move_state["outputs"] = {}
    for item in plan["files"]:
        destination = item["destination"]
        equal, actual = _media_verified(plan, item, move_state)
        if actual is None:
            raise ValueError(f"Destination missing before source removal: {destination}")
        owner = move_state["source_ids"].get(tuple(actual[:2]))
        if owner is not None and owner != item["source"]:
            raise ValueError(f"Source aliases another output: {owner} -> {destination}")
        if not equal:
            raise ValueError(f"Destination content changed before source removal: {destination}")
        outputs[destination] = actual
    documents = move_state["documents"] = {}
    for path, data, category in _documents(plan, poster_bytes):
        with _regular(path) as fd:
            actual = _snapshot(fd)
        if tuple(actual[:2]) in move_state["source_ids"]:
            raise ValueError(f"Source aliases output metadata/poster: {path}")
        if not _document_matches(_read_small(path, max(MAX_NFO_BYTES, len(data))), data, category):
            raise ValueError(f"Metadata/poster changed before source removal: {path}")
        documents[path] = actual


def _check_item_output(plan, item, root_fd, move_state):
    """Before removing one source: only its own media destination, by stat
    snapshot against the barrier. Metadata rewrites (Jellyfin) are reported
    as warnings afterwards, never a reason to abort a half-finished move."""
    _root_unchanged(plan["output_root"], root_fd)
    destination = item["destination"]
    with _regular(destination) as fd:
        actual = _snapshot(fd)
    owner = move_state["source_ids"].get(tuple(actual[:2]))
    if owner is not None and owner != item["source"]:
        raise ValueError(f"Source aliases another output: {owner} -> {destination}")
    if actual != move_state["outputs"][destination]:
        raise ValueError(f"Destination changed before source removal: {destination}")


def _metadata_change_warnings(move_state, result):
    for path, expected in move_state.get("documents", {}).items():
        try:
            with _regular(path) as fd:
                actual = _snapshot(fd)
        except (OSError, ValueError):
            actual = None
        if actual != expected:
            result["warnings"].append(f"Metadata/poster changed after verification (e.g. Jellyfin NFO saver); media move unaffected: {path}")


def _finalize_move(plan, root_fd, result, move_state, poster_bytes):
    # A complete barrier, not a verify-one/delete-one interleave: a failure in
    # the last member or document must leave every source intact.
    _verify_move_barrier(plan, root_fd, move_state, poster_bytes)
    _sync_move_outputs(plan, root_fd, move_state)
    for item in plan["files"]:
        source = item["source"]
        try:
            _check_move_source(plan, source, move_state)
            _check_item_output(plan, item, root_fd, move_state)
            _remove_move_source(plan, item, root_fd, result, move_state)
        except Exception as exc:
            result["source_cleanup_errors"].append({"path": source, "error": str(exc)})
            raise


def _sync_move_outputs(plan, root_fd, move_state):
    # A verified pathname is not yet a durable copy: flush linked/existing
    # files too, then every new directory edge up to the locked output root.
    root = Path(plan["output_root"])
    directories = set()
    for path, expected in move_state["outputs"].items():
        with _regular(path) as fd:
            if _snapshot(fd) != expected:
                raise ValueError(f"Output changed before durability barrier: {path}")
            os.fsync(fd)
    for path in move_state["documents"]:
        try:
            with _regular(path) as fd:
                os.fsync(fd)  # a metadata rewrite here is only a warning later
        except (FileNotFoundError, ValueError):
            pass
    for path in list(move_state["outputs"]) + list(move_state["documents"]):
        directory = Path(path).parent
        while directory != root and directory.is_relative_to(root):
            directories.add(str(directory))
            directory = directory.parent
    for path in sorted(directories, key=lambda value: len(Path(value).parts), reverse=True):
        with _directory(path) as fd:
            os.fsync(fd)
    os.fsync(root_fd)
    _root_unchanged(str(root), root_fd)


def _rename_noreplace(src_fd, src, dst_fd, dst):
    """Linux atomic, no-clobber rename; never degrade to replacing rename."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "Safe source finalization requires renameat2") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), 1):  # RENAME_NOREPLACE
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), src)


def _source_name_absent(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError("Source pathname was recreated externally; not removed")


def _remove_move_source(plan, item, root_fd, result, move_state):
    # stat()+unlink() on the public source name has an unavoidable replacement
    # race. Capture that name in a private same-filesystem directory instead,
    # verify what was actually captured, and unlink only there. A replacement
    # captured by rename is restored without clobbering, never unlinked.
    source = item["source"]
    path = Path(source)
    with _directory(str(path.parent)) as parent:
        if _snapshot(parent)[:2] != move_state["parents"][source]:
            raise ValueError("Source parent was replaced before finalization")
        temporary = ".normal-media-move-" + uuid.uuid4().hex + ".tmp"
        os.mkdir(temporary, mode=0o700, dir_fd=parent)
        holding = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        captured = False
        try:
            _rename_noreplace(parent, path.name, holding, path.name)
            captured = True
            os.fsync(parent)
            os.fsync(holding)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=holding)
            try:
                # The captured inode must be exactly the verified source
                # (dev, ino, size, mtime_ns); no second content read.
                if (not stat.S_ISREG(os.fstat(fd).st_mode)
                        or _snapshot(fd) != plan["source_state"][source]):
                    raise ValueError("Captured source was replaced or changed; not removed")
                with _directory(str(path.parent)) as current:
                    if _snapshot(current)[:2] != move_state["parents"][source]:
                        raise ValueError("Source parent changed during finalization")
                _source_name_absent(parent, path.name)
                _check_item_output(plan, item, root_fd, move_state)
                state = os.stat(path.name, dir_fd=holding, follow_symlinks=False)
                if (not stat.S_ISREG(state.st_mode)
                        or [state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns] != plan["source_state"][source]):
                    raise ValueError("Captured source identity changed; not removed")
                os.unlink(path.name, dir_fd=holding)
                captured = False
                result["source_removed"] += 1
                result["moved"] += 1
                result["remaining_sources"].remove(source)
                os.fsync(holding)
                os.fsync(parent)
                _source_name_absent(parent, path.name)
            finally:
                os.close(fd)
        except Exception:
            if captured:
                try:
                    _rename_noreplace(holding, path.name, parent, path.name)
                    captured = False
                    os.fsync(parent)
                    os.fsync(holding)
                except Exception as restore:
                    result["source_cleanup_errors"].append({"path": source, "error": str(restore)})
                    if captured:
                        result["recovery_sources"].append({"source": source,
                            "path": str(path.parent / temporary / path.name), "error": str(restore)})
            raise
        finally:
            os.close(holding)
            if not captured:
                os.rmdir(temporary, dir_fd=parent)
                os.fsync(parent)


def _prune_move_directories(move_state, result):
    # Only recorded ancestor chains, never a scan/rmtree of a task or library.
    for directory, identity in sorted(move_state["directories"].items(),
                                      key=lambda item: len(Path(item[0]).parts), reverse=True):
        path = Path(directory)
        try:
            with _directory(str(path.parent)) as parent:
                state = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISDIR(state.st_mode) or [state.st_dev, state.st_ino] != identity:
                    raise ValueError("Source directory was replaced; not pruned")
                os.rmdir(path.name, dir_fd=parent)
                result["directories_pruned"] += 1
                os.fsync(parent)
        except OSError as exc:
            if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                result["directory_cleanup_errors"].append({"path": directory, "error": str(exc)})
        except ValueError as exc:
            result["directory_cleanup_errors"].append({"path": directory, "error": str(exc)})


def _apply(plan, root_fd, result, created, poster_bytes, move_state=None):
    root = plan["output_root"]

    def equal(item):
        # Move: hash-once verifier (same inode => no read). Import: byte compare.
        if move_state is not None:
            return _media_verified(plan, item, move_state)[0]
        return _files_equal(item["source"], item["destination"])

    for item in plan["files"]:
        if equal(item):
            result["existing"] += 1
            continue
        with _target_parent(root_fd, root, item["destination"], create=True) as (parent, name):
            status = _publish_source(item["source"], plan["source_state"][item["source"]], parent, name, created,
                                     item["destination"], move_state["digests"] if move_state is not None else None)
            result[status] += 1
    for path, data, category in _documents(plan, poster_bytes):
        try:
            old = _read_small(path, max(MAX_NFO_BYTES, len(data)))
        except FileNotFoundError:
            old = None
        if old is not None and _document_matches(old, data, category):
            result["existing"] += 1
            if old != data:
                result["warnings"].append(f"Kept equivalent existing NFO (same provider IDs): {path}")
        else:
            with _target_parent(root_fd, root, path, create=True) as (parent, name):
                _publish_bytes(parent, name, data, created, path)
                result[category] += 1
    for item in plan["files"]:
        with _regular(item["source"]) as fd:
            if _snapshot(fd) != plan["source_state"][item["source"]]:
                raise ValueError("Source changed during execution")
        if not equal(item):
            raise OSError(f"Destination verification failed: {item['destination']}")
        result["verified"] += 1
    for path, data, category in _documents(plan, poster_bytes):
        if not _document_matches(_read_small(path, max(MAX_NFO_BYTES, len(data))), data, category):
            raise OSError(f"Metadata/poster verification failed: {path}")
        result["verified"] += 1
    _root_unchanged(root, root_fd)


def _root_unchanged(root, root_fd):
    with _directory(root) as current:
        if _snapshot(current)[:2] != _snapshot(root_fd)[:2]:
            raise ValueError("Output root was replaced; refusing writes through a stale root")


def _episode(path):
    stem = Path(path).stem
    parents = [m for part in Path(path).parts[:-1] if (m := _SEASON.fullmatch(part))]
    seasons = {int(m[1] or m[2]) for m in parents}
    if len(seasons) > 1:
        raise ValueError(f"Conflicting parent seasons: {path}")
    matches = list(_EP.finditer(stem))
    if len(matches) > 1:
        raise ValueError(f"Multi-episode files are explicitly unsupported: {path}")
    if matches:
        match = matches[0]
        season, episode = int(match[1] or match[3]), int(match[2] or match[4])
    else:
        matches = list(re.finditer(r"(?i)(?<![a-z0-9])(?:e|episode[ ._-]*)(\d{1,3})(?!\d)", stem))
        if len(seasons) != 1 or len(matches) != 1:
            raise ValueError(f"Ambiguous episode (explicit season/episode required): {path}")
        match = matches[0]
        season, episode = next(iter(seasons)), int(match[1])
    if _MULTI_EP_TAIL.match(stem[match.end():]):
        raise ValueError(f"Multi-episode files are explicitly unsupported: {path}")
    if episode == 0 or (seasons and season not in seasons):
        raise ValueError(f"Invalid or conflicting episode: {path}")
    return season, episode

_EP = re.compile(r"(?i)(?<![a-z0-9])(?:s(\d{1,2})e(\d{1,3})|(\d{1,2})x(\d{1,3}))(?!\d)")
# A second episode right after the first: E06 / -E06 / x06 / -06 / +06 /
# " S01E06". Codec tokens (x264/x265, h264/h265) and resolutions are not.
_MULTI_EP_TAIL = re.compile(r"(?i)(?:[ ._-]*e\d{1,3}(?![0-9a-z])"
                            r"|[ ._-]*x(?!26[45](?!\d))\d{1,3}(?![0-9a-z])"
                            r"|[ ._-]+s\d{1,2}e\d"
                            r"|\s*[-+]\s*\d{1,3}(?![0-9a-z]))")
_SEASON = re.compile(r"(?i)(?<![a-z0-9])(?:s(\d{1,2})|season[ ._-]*(\d{1,2}))(?![a-z0-9])")
_RELEASE = re.compile(r"(?i)(?<![a-z0-9])(?:\d{3,4}p|web[ ._-]?(?:dl|rip)|blu[ ._-]?ray|b[dr]rip|hdtv|dvd(?:rip)?|[xh][ ._-]?26[45]|hevc|avc|remux|complete)(?![a-z0-9])")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def infer_media_query(task_name: str, filenames: list[str] = []) -> dict:
    """Infer a search hint, not downloader provenance or episode numbers.

    The default list is never modified. Years without a preceding title (e.g.
    '1917') are titles, not automatically production years.
    """
    if not isinstance(task_name, str) or not task_name.strip():
        raise ValueError("task_name must be a nonempty string")
    name = Path(task_name).name
    name = re.sub(r"(?i)\.(mkv|mp4|avi|mov|m4v|ts|m2ts|wmv|webm)$", "", name)
    hints = [name] + [str(p) for p in filenames]
    kind = "tv" if any(_EP.search(s) or _SEASON.search(s) for s in hints) else "movie"
    stops = [m.start() for pattern in (_EP, _SEASON, _RELEASE)
             if (m := pattern.search(name))]
    title = name[:min(stops)] if stops else name
    year = None
    for match in _YEAR.finditer(title):
        if re.sub(r"[\W_]", "", title[:match.start()]):
            year = int(match.group())
            title = title[:match.start()]
            break
    title = re.sub(r"\[[^\]]*\]", " ", title)
    title = re.sub(r"[._]+", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" -()[]")
    if not title:
        raise ValueError("Cannot infer an unambiguous title")
    return {"kind": kind, "title": title, "year": year}

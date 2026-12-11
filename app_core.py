import asyncio
import base64
import copy
import hashlib
import hmac
import json
import errno
import os
import posixpath
import re
import secrets
import shutil
import stat
import tempfile
import time
from pathlib import Path
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp
import title_providers

from config import (
    BOT_TASKS_FILE, CLEANUP_PATH, DATA_DIR, DEFAULT_GOPEED_DOWNLOAD_PATH,
    GOPEED_TOKEN, GOPEED_URL, JAVMASTER_RESOURCE_STATE_FILE,
    JAVMASTER_SETTINGS_FILE, WATCHLIST_FILE,
)

from jav_scraper import TITLE_TRANSLATION_TARGETS, scrape_movie as scrape_single_movie

ACTRESS_WATCHLIST_FILE = os.environ.get("ACTRESS_WATCHLIST_FILE", f"{DATA_DIR}/actress_watchlist.json")
SETTINGS_FILE = JAVMASTER_SETTINGS_FILE
RESOURCE_STATE_FILE = JAVMASTER_RESOURCE_STATE_FILE
try:
    from config import DOTENV_FILE as _CONFIG_DOTENV_FILE
except ImportError:  # older config.py
    _CONFIG_DOTENV_FILE = os.environ.get("JAVMASTER_DOTENV_FILE") or os.path.join(DATA_DIR, ".env")
# Writable data volume, not the (read-only) image working directory.
DOTENV_FILE = _CONFIG_DOTENV_FILE
CODE_RE = re.compile(r"\b[A-Z]{2,8}-\d{2,5}\b")
NYAA_NS = "{https://sukebei.nyaa.si/xmlns/nyaa}"
DEFAULT_SETTINGS = {
    "language": "zh",
    "discord_enabled": True,
    "bot_token_set": True,
    # Backward compatible legacy fields.
    "auto_code_search": False,
    "auto_code_search_interval_min": 30,
    # New scheduler fields.
    "code_search_enabled": False,
    "code_search_schedule_mode": "interval",  # interval | daily
    "code_search_interval_hours": 6,
    "code_search_daily_time": "09:00",
    "actress_search_enabled": False,
    "actress_search_schedule_mode": "interval",  # interval | daily
    "actress_search_interval_hours": 12,
    "actress_search_daily_time": "09:30",
    "preview_images": True,
    "auto_remove_code_after_push": False,
    "download_completion_notify_enabled": True,
    # Downloader connection overrides. Empty secrets mean use saved/config fallback.
    "download_client": "gopeed",  # gopeed | qbittorrent | aria2
    "gopeed_url": GOPEED_URL,
    "gopeed_username": "",
    "gopeed_download_path": DEFAULT_GOPEED_DOWNLOAD_PATH,
    "gopeed_token_set": bool(GOPEED_TOKEN),
    "qbittorrent_url": "http://192.168.8.88:8080",
    "qbittorrent_username": "admin",
    "qbittorrent_download_path": "/downloads",
    "qbittorrent_password_set": False,
    "aria2_url": "http://192.168.8.88:6800/jsonrpc",
    "aria2_secret_set": False,
    "aria2_download_path": "/downloads",
    "scrape_output_path": "/downloads/JAV_Sorted",
    "title_translation_target": "",
    "web_title_translation_target": "",  # independent opt-in; never inherited from NFO
    "title_translation_provider": "google_v1",
    "azure_translate_region": "",
    "shows_output_path": "/shows",
    "movies_output_path": "/movies",
    "scrape_remove_task_after_success": False,
    "jellyfin_enabled": False,
    "jellyfin_url": "",
    "jellyfin_api_key_set": False,
}
WEB_PASSWORD_SALT = "javmaster:v1:"
DEFAULT_WEB_USERNAME = os.environ.get("WEB_USERNAME", "admin")
DEFAULT_WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "change-me-now")
# Kept for backward compatibility with older imports; no longer used for login.
DEFAULT_WEB_PASSWORD_HASH = hashlib.sha256((WEB_PASSWORD_SALT + DEFAULT_WEB_PASSWORD).encode("utf-8")).hexdigest()
# Settings keys that must never be sent to the browser.
SECRET_SETTING_KEYS = ("gopeed_token", "qbittorrent_password", "aria2_secret", "jellyfin_api_key", "web_password_hash", "web_password", *title_providers.KEY_FIELDS.values())
# Completed-task keys remembered for download notifications. Current done
# tasks are always kept; this only caps tasks that already left the list.
_COMPLETION_SEEN_CAP = 5000
JAVMASTER_TASKS_FILE = os.environ.get("JAVMASTER_TASKS_FILE", f"{DATA_DIR}/javmaster_tasks.json")
JAVMASTER_TASK_TAG = "JavMaster"


def _json_default(default):
    return [] if default is None else copy.deepcopy(default)


class JsonStateReadError(OSError):
    """A JSON state file exists but could not be read safely (update refused)."""


def _read_json_state(path, default=None):
    """Read a JSON state file -> (data, problem).

    ``problem`` is None on success / missing file, otherwise a dict with
    ``kind`` ('os' for read errors, 'decode' for corrupt JSON), ``error`` and
    ``backup_ok``. A corrupt file gets a timestamped copy first, so a following
    save can never silently destroy the only copy of the user's watchlists.
    """
    if not os.path.exists(path):
        return _json_default(default), None
    last_exc = None
    for attempt in range(3):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f), None
        except FileNotFoundError:
            return _json_default(default), None
        except (OSError, ValueError) as exc:
            last_exc = exc
            time.sleep(0.05 * (attempt + 1))
    kind = "decode" if isinstance(last_exc, ValueError) else "os"
    backup_ok = False
    try:
        backup = f"{path}.corrupt-{int(time.time())}"
        if not os.path.exists(backup):
            shutil.copy2(path, backup)
        backup_ok = True
        print(f"⚠️ JSON state file unreadable ({last_exc}); kept a copy at {backup}")
    except Exception as exc:  # pragma: no cover - best effort
        print(f"⚠️ JSON state file unreadable ({last_exc}); backup failed: {exc}")
    return _json_default(default), {"kind": kind, "error": last_exc, "backup_ok": backup_ok}


def _load_json_sync(path, default=None, strict=False):
    """Read a JSON state file, falling back to ``default`` when unreadable.

    ``strict`` (used before a read-modify-write) raises JsonStateReadError
    when the file exists but could not be read (OSError) or its corrupt copy
    could not be backed up, so the real file is never replaced by
    default + change.
    """
    data, problem = _read_json_state(path, default)
    if strict and problem and (problem["kind"] == "os" or not problem["backup_ok"]):
        raise JsonStateReadError(f"JSON 状态文件无法读取，已拒绝覆盖: {path} ({problem['error']})")
    return data


def _compute_umask():
    # Only at import (single-threaded): os.umask is process-wide, so flipping
    # it from worker threads would make other threads' new files world-writable.
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


_UMASK = _compute_umask()


def _current_umask():
    """Process umask captured at import; never changes the umask at runtime."""
    return _UMASK


def _secret_json_files():
    return {os.path.abspath(SETTINGS_FILE)}


def _json_target_mode(path):
    """Mode for a rewritten JSON file: keep an existing file's mode; new files
    get 0600 when they hold secrets, else 0666 & ~umask. Secret files never
    keep group/other bits (an earlier version wrote settings as 0644)."""
    secret = os.path.abspath(path) in _secret_json_files()
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        mode = None
    if secret:
        return 0o600 if mode is None else ((mode & 0o700) | 0o600)
    return (0o666 & ~_UMASK) if mode is None else mode


def _save_json_sync(path, data):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    mode = _json_target_mode(path)
    fd, tmp_path = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


async def load_json(path, default=None):
    return await asyncio.to_thread(_load_json_sync, path, default)


# One process-wide lock for every JSON state file: the Web UI, the Discord bot
# and background schedulers all run in this process and share these files.
_RESOURCE_STATE_SAVE_LOCK = asyncio.Lock()
_JSON_LOCK = _RESOURCE_STATE_SAVE_LOCK


async def update_json(path, default, mutate):
    """Atomic read-modify-write of one JSON file under the shared lock.

    ``mutate`` receives the freshly loaded data and either mutates it in place
    (return None) or returns the replacement. Long-running jobs must use this
    for their final write instead of saving a snapshot taken minutes earlier.
    """
    async with _JSON_LOCK:
        def _do():
            # strict: never replace a file we failed to read with default+change.
            data = _load_json_sync(path, default, strict=True)
            replacement = mutate(data)
            if replacement is not None:
                data = replacement
            _save_json_sync(path, data)
            return data
        return await asyncio.to_thread(_do)


def _merge_download_completion_notify(existing, incoming):
    """Preserve completed-download notification state across concurrent writers.

    Resource state is shared by code-resource updates, actress refreshes, Web
    acknowledgement endpoints, and the download-completion scheduler. Some of
    those jobs keep a long-lived copy of the state while they scrape remote
    sites. Without merging, a later save from that stale copy can erase the
    scheduler's freshly recorded `seen` keys, causing the same completed torrent
    to be announced again on the next minute tick.
    """
    if not isinstance(existing, dict) or not isinstance(incoming, dict):
        return incoming
    old_clients = (((existing.get("download_completion_notify") or {}).get("clients")) or {})
    if not old_clients:
        return incoming
    notify = incoming.setdefault("download_completion_notify", {})
    clients = notify.setdefault("clients", {})
    for client, old_state in old_clients.items():
        if not isinstance(old_state, dict):
            continue
        new_state = clients.setdefault(client, {})
        if old_state.get("initialized"):
            new_state["initialized"] = True
        if old_state.get("last_checked") and int(old_state.get("last_checked") or 0) > int(new_state.get("last_checked") or 0):
            new_state["last_checked"] = old_state.get("last_checked")
        seen = new_state.get("seen") if isinstance(new_state.get("seen"), dict) else {}
        for key, ts in (old_state.get("seen") or {}).items():
            try:
                old_ts = int(ts or 0)
                cur_ts = int(seen.get(key) or 0)
            except Exception:
                old_ts, cur_ts = 0, 0
            if key not in seen or old_ts > cur_ts:
                seen[key] = ts
        if len(seen) > _COMPLETION_SEEN_CAP:
            seen = dict(sorted(seen.items(), key=lambda kv: int(kv[1] or 0), reverse=True)[:_COMPLETION_SEEN_CAP])
        new_state["seen"] = seen
    return incoming


async def save_json(path, data):
    async with _JSON_LOCK:
        def _save():
            data_to_save = data
            try:
                if os.path.abspath(path) == os.path.abspath(RESOURCE_STATE_FILE) and isinstance(data, dict) and os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                    data_to_save = _merge_download_completion_notify(existing, data)
            except Exception:
                data_to_save = data
            _save_json_sync(path, data_to_save)
        await asyncio.to_thread(_save)


PBKDF2_ITERATIONS = 240_000


def _legacy_password_hash(password):
    return hashlib.sha256((WEB_PASSWORD_SALT + str(password)).encode("utf-8")).hexdigest()


def hash_web_password(password, *, salt=None, iterations=PBKDF2_ITERATIONS):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt.encode("ascii"), int(iterations)).hex()
    return f"pbkdf2_sha256${int(iterations)}${salt}${digest}"


def verify_password_hash(password, stored):
    """Constant-time check for PBKDF2 hashes and legacy salted SHA-256 hashes."""
    stored = str(stored or "")
    password = str(password or "")
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, iterations, salt, digest = stored.split("$", 3)
            candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), int(iterations)).hex()
        except Exception:
            return False
        return hmac.compare_digest(candidate, digest)
    return bool(stored) and hmac.compare_digest(_legacy_password_hash(password), stored)


async def get_web_auth_settings():
    settings = await load_json(SETTINGS_FILE, {})
    if not isinstance(settings, dict):
        settings = {}
    stored = str(settings.get("web_password_hash") or "")
    return {
        "username": str(settings.get("web_username") or DEFAULT_WEB_USERNAME),
        "password_hash": stored,
        "uses_default_password": not stored and DEFAULT_WEB_PASSWORD == "change-me-now",
    }


def _password_matches(auth, password):
    if auth.get("password_hash"):
        return verify_password_hash(password, auth["password_hash"])
    return hmac.compare_digest(str(password or "").encode("utf-8"), DEFAULT_WEB_PASSWORD.encode("utf-8"))


async def verify_web_login(username, password):
    auth = await get_web_auth_settings()
    user_ok = hmac.compare_digest(str(username or "").encode("utf-8"), auth["username"].encode("utf-8"))
    pass_ok = await asyncio.to_thread(_password_matches, auth, password)
    if not (user_ok and pass_ok):
        return False
    if auth.get("password_hash") and not auth["password_hash"].startswith("pbkdf2_sha256$"):
        # Transparent upgrade of the old fast SHA-256 hash after a successful login.
        new_hash = await asyncio.to_thread(hash_web_password, password)
        def _upgrade(settings):
            if not isinstance(settings, dict):
                return None
            if settings.get("web_password_hash") == auth["password_hash"]:
                settings["web_password_hash"] = new_hash
            return None
        await update_json(SETTINGS_FILE, {}, _upgrade)
    return True


async def change_web_password(current_password, new_password, username=None):
    auth = await get_web_auth_settings()
    if not await asyncio.to_thread(_password_matches, auth, current_password):
        return {"ok": False, "error": "当前密码不正确"}
    new_password = str(new_password or "")
    if len(new_password) < 8:
        return {"ok": False, "error": "新密码至少需要 8 位"}
    new_hash = await asyncio.to_thread(hash_web_password, new_password)
    new_username = str(username).strip() if username is not None and str(username).strip() else auth["username"]
    def _apply(settings):
        if not isinstance(settings, dict):
            settings = {}
        settings["web_username"] = new_username
        settings["web_password_hash"] = new_hash
        return settings
    await update_json(SETTINGS_FILE, {}, _apply)
    return {"ok": True, "username": new_username}


def _url_origin(url):
    """(scheme, host, port) compared case-insensitively; paths do not count."""
    text = str(url or "").strip()
    if not text:
        return ("", "", None)
    try:
        parts = urlsplit(text)
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return ("invalid", text.lower(), None)
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return (scheme, host, port)


def _same_origin(a, b):
    return _url_origin(a) == _url_origin(b)


def _env_gopeed_token_for(url):
    """Env GOPEED_TOKEN only belongs to the env GOPEED_URL's origin."""
    if not GOPEED_TOKEN:
        return ""
    if _same_origin(normalize_gopeed_url(url), normalize_gopeed_url(GOPEED_URL)):
        return GOPEED_TOKEN
    return ""


def _merge_settings_sync(settings):
    """Browser-safe effective settings from the raw settings file content."""
    if not isinstance(settings, dict):
        settings = {}
    merged = dict(DEFAULT_SETTINGS)
    merged.update(settings)
    # Migrate legacy code-search setting into the new scheduler fields when absent.
    if "code_search_enabled" not in settings:
        merged["code_search_enabled"] = bool(settings.get("auto_code_search", False))
    if "code_search_interval_hours" not in settings and settings.get("auto_code_search_interval_min"):
        try:
            merged["code_search_interval_hours"] = max(1, round(float(settings.get("auto_code_search_interval_min")) / 60, 2))
        except Exception:
            pass
    try:
        from config import TOKEN
        merged["bot_token_set"] = bool(TOKEN and not str(TOKEN).startswith("PUT_"))
    except Exception:
        merged["bot_token_set"] = False
    client = str(merged.get("download_client") or "gopeed").lower()
    if client not in {"gopeed", "qbittorrent", "aria2"}:
        client = "gopeed"
    merged["download_client"] = client
    merged["gopeed_url"] = str(merged.get("gopeed_url") or GOPEED_URL)
    merged["gopeed_username"] = str(merged.get("gopeed_username") or "")
    merged["gopeed_download_path"] = str(merged.get("gopeed_download_path") or "/app/Downloads/video")
    merged["gopeed_token_set"] = bool(settings.get("gopeed_token") or _env_gopeed_token_for(merged["gopeed_url"]))
    merged["qbittorrent_url"] = str(merged.get("qbittorrent_url") or "http://192.168.8.88:8080")
    merged["qbittorrent_username"] = str(merged.get("qbittorrent_username") or "")
    merged["qbittorrent_download_path"] = str(merged.get("qbittorrent_download_path") or "/downloads")
    merged["qbittorrent_password_set"] = bool(settings.get("qbittorrent_password"))
    merged["aria2_url"] = str(merged.get("aria2_url") or "http://192.168.8.88:6800/jsonrpc")
    merged["aria2_download_path"] = str(merged.get("aria2_download_path") or "/downloads")
    merged["aria2_secret_set"] = bool(settings.get("aria2_secret"))
    merged["scrape_output_path"] = str(merged.get("scrape_output_path") or "/downloads/JAV_Sorted")
    if merged["title_translation_target"] not in TITLE_TRANSLATION_TARGETS:
        merged["title_translation_target"] = ""
    if merged["web_title_translation_target"] not in TITLE_TRANSLATION_TARGETS:
        merged["web_title_translation_target"] = ""
    # A pre-provider opt-in was ONLY to the local service, even if its URL is now unset.
    if 'title_translation_provider' not in settings and merged['title_translation_target']:
        merged['title_translation_provider'] = 'local'
    provider = merged['title_translation_provider']
    if provider not in title_providers.PROVIDERS:
        provider = merged['title_translation_provider'] = ''  # corrupt setting: no outbound calls
    for field in title_providers.KEY_FIELDS.values():
        merged[field + '_set'] = title_providers.valid_key(settings.get(field))
    key = settings.get(title_providers.KEY_FIELDS.get(provider), '')
    merged['title_translation_configured'] = title_providers.configured(provider, key)
    merged['title_translation_local_configured'] = title_providers.configured('local')
    if not title_providers.valid_region(merged['azure_translate_region']):
        merged['azure_translate_region'] = ''
    merged["scrape_remove_task_after_success"] = bool(merged.get("scrape_remove_task_after_success", False))
    merged["download_completion_notify_enabled"] = bool(merged.get("download_completion_notify_enabled", True))
    merged["jellyfin_enabled"] = bool(merged.get("jellyfin_enabled", False))
    merged["jellyfin_url"] = str(merged.get("jellyfin_url") or "").rstrip("/")
    merged["jellyfin_api_key_set"] = bool(settings.get("jellyfin_api_key"))
    # Never return persisted secrets (including the login password hash) to the browser.
    for secret_key in SECRET_SETTING_KEYS:
        merged.pop(secret_key, None)
    return merged


async def get_settings():
    settings = await load_json(SETTINGS_FILE, {})
    return _merge_settings_sync(settings)


async def display_translation_preferences():
    """Private provider arguments from one coherent snapshot. Never serialize the key."""
    # The general JSON loader backs up corrupt files. This read-only feature
    # must not create even a recovery file or emit a per-view log entry.
    def read_only():
        try:
            with open(SETTINGS_FILE, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError, RecursionError):
            return {}
    raw = await asyncio.to_thread(read_only)
    raw = raw if isinstance(raw, dict) else {}
    effective = _merge_settings_sync(raw)
    provider = effective['title_translation_provider']
    key = raw.get(title_providers.KEY_FIELDS.get(provider), '')
    return effective['web_title_translation_target'], provider, key, effective['azure_translate_region']


_SETTINGS_ALLOWED_KEYS = frozenset({
    "language", "discord_enabled", "auto_code_search", "auto_code_search_interval_min", "preview_images", "auto_remove_code_after_push",
    "code_search_enabled", "code_search_schedule_mode", "code_search_interval_hours", "code_search_daily_time",
    "actress_search_enabled", "actress_search_schedule_mode", "actress_search_interval_hours", "actress_search_daily_time",
    "download_client",
    "gopeed_webui_url", "qbittorrent_webui_url", "aria2_webui_url",
    "gopeed_url", "gopeed_username", "gopeed_download_path",
    "qbittorrent_url", "qbittorrent_username", "qbittorrent_download_path",
    "aria2_url", "aria2_download_path",
    "scrape_output_path", "scrape_remove_task_after_success", "title_translation_target",
    "title_translation_provider", "azure_translate_region", "web_title_translation_target",
    "shows_output_path", "movies_output_path",
    "download_completion_notify_enabled",
    "jellyfin_enabled", "jellyfin_url",
})
# (url key, secret key, *_set flag, normaliser, default URL) for "secret follows URL".
_CONNECTION_SECRETS = (
    ("gopeed_url", "gopeed_token", "gopeed_token_set", lambda u: normalize_gopeed_url(u), lambda: GOPEED_URL),
    ("qbittorrent_url", "qbittorrent_password", "qbittorrent_password_set", lambda u: normalize_base_url(u), lambda: "http://192.168.8.88:8080"),
    ("aria2_url", "aria2_secret", "aria2_secret_set", lambda u: str(u or "").strip(), lambda: "http://192.168.8.88:6800/jsonrpc"),
    ("jellyfin_url", "jellyfin_api_key", "jellyfin_api_key_set", lambda u: normalize_jellyfin_url(u), lambda: ""),
)
# Login credentials are only changed by change_web_password().
_SETTINGS_AUTH_KEYS = ("web_password_hash", "web_username", "web_password_salt", "web_password")


async def save_settings(payload):
    payload = dict(payload or {})
    if "title_translation_target" in payload and payload["title_translation_target"] not in TITLE_TRANSLATION_TARGETS:
        raise ValueError("title_translation_target must be '', 'zh', 'en' or 'ja'")
    if 'web_title_translation_target' in payload and payload['web_title_translation_target'] not in TITLE_TRANSLATION_TARGETS:
        raise ValueError("Unsupported display title translation target")
    if 'title_translation_provider' in payload and payload['title_translation_provider'] not in title_providers.PROVIDERS:
        raise ValueError('Unsupported title translation provider')
    if 'azure_translate_region' in payload and not title_providers.valid_region(payload['azure_translate_region']):
        raise ValueError('Invalid Azure translation region')
    for field in title_providers.KEY_FIELDS.values():
        if field in payload and payload[field] != '' and not title_providers.valid_key(payload[field]):
            raise ValueError('Invalid translation credential')
    warnings = []
    bot_token_saved = False
    # .env first: a failure here (e.g. read-only file) must not lose the other settings.
    if "bot_token" in payload and str(payload["bot_token"]).strip():
        try:
            await update_config_token(str(payload["bot_token"]).strip())
            bot_token_saved = True
        except Exception as exc:
            warnings.append(f"Discord Bot Token 保存失败（其它设置已保存）: {exc}")

    def _new_secret(key):
        return key in payload and bool(str(payload[key] or "").strip())

    def _apply(raw):
        if not isinstance(raw, dict):
            raw = {}
        before = dict(raw)
        current = _merge_settings_sync(before)
        for field in title_providers.KEY_FIELDS.values():
            if payload.get(field):  # omitted or empty means preserve existing key
                raw[field] = payload[field]
        for key in _SETTINGS_ALLOWED_KEYS:
            if key in payload:
                raw[key] = payload[key]
        for url_key, secret_key, flag, normalize, default_url in _CONNECTION_SECRETS:
            if _new_secret(secret_key):
                raw[secret_key] = str(payload[secret_key]).strip()
                raw[flag] = True
                continue
            if url_key not in payload:
                continue
            old_url = normalize(before.get(url_key) or default_url())
            new_url = normalize(payload.get(url_key) or default_url())
            if not _same_origin(old_url, new_url):
                # The stored secret belongs to the old server; never send it elsewhere.
                raw.pop(secret_key, None)
                raw[flag] = False
        if bot_token_saved:
            raw["bot_token_set"] = True
        for key, value in DEFAULT_SETTINGS.items():
            raw.setdefault(key, current.get(key, value))
        # Fresh data is mutated in place: login credentials are left exactly as read.
        for key in _SETTINGS_AUTH_KEYS:
            if key in before:
                raw[key] = before[key]
            else:
                raw.pop(key, None)
        return raw

    saved = await update_json(SETTINGS_FILE, {}, _apply)
    result = _merge_settings_sync(saved)
    if bot_token_saved:
        result["bot_token_set"] = True
    result["restart_required"] = bot_token_saved or "discord_enabled" in payload
    result["warnings"] = warnings
    return result


def _quote_env_value(value):
    value = str(value or "")
    if not value or any(ch.isspace() for ch in value) or any(ch in value for ch in ('#', '"', "'", "\\", "$")):
        return json.dumps(value, ensure_ascii=False)
    return value


def set_dotenv_value(key, value):
    """Atomically set KEY=value in DOTENV_FILE (same-dir temp + fsync + rename).

    Keeps the existing file's mode; a new file is created 0600 (it holds the
    Discord bot token).
    """
    value = str(value or "")
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"{key} 不能包含换行或空字符")
    path = DOTENV_FILE
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    lines = []
    mode = 0o600
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        mode = stat.S_IMODE(os.stat(path).st_mode)
    out = []
    replaced = False
    for line in lines:
        if re.match(rf"^\s*{re.escape(key)}\s*=", line):
            out.append(f"{key}={_quote_env_value(value)}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={_quote_env_value(value)}")
    content = "\n".join(out).rstrip() + "\n"
    fd, tmp_path = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp_path, path)
        except OSError as exc:
            if exc.errno not in (errno.EBUSY, errno.EXDEV):
                raise
            # A single-file bind mount cannot be replaced; rewrite it in place.
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.unlink(tmp_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _secret_for_override(overrides, raw, url_key, secret_key, saved_url, fallback="", normalize=None):
    """Pick the secret for a connection (test) request.

    An explicit secret in ``overrides`` always wins. Otherwise the saved secret
    is used only when the URL is unchanged, so a connection test pointed at a
    new/foreign URL can never receive the stored token or password.
    """
    normalize = normalize or normalize_base_url
    explicit = str(overrides.get(secret_key) or "").strip()
    if explicit:
        return explicit
    override_url = overrides.get(url_key)
    if override_url is not None and str(override_url).strip():
        if normalize(override_url).rstrip("/").lower() != normalize(saved_url).rstrip("/").lower():
            return ""
    return str(raw.get(secret_key) or fallback or "").strip()


async def update_config_token(token):
    # Open-source safe behavior: never rewrite config.py with secrets. Store runtime
    # tokens in .env; Docker Compose reads it on the next container restart.
    await asyncio.to_thread(set_dotenv_value, "DISCORD_BOT_TOKEN", token)


def normalize_gopeed_url(url):
    url = str(url or GOPEED_URL).strip() or GOPEED_URL
    # Accept either the Gopeed root (http://host:9999) or the REST base (http://host:9999/api/v1).
    if not url.rstrip("/").endswith("/api/v1"):
        url = url.rstrip("/") + "/api/v1"
    return url


async def gopeed_connection_settings(include_secret=False, overrides=None):
    raw = await load_json(SETTINGS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    overrides = overrides or {}
    url = normalize_gopeed_url(overrides.get("gopeed_url") or raw.get("gopeed_url") or GOPEED_URL)
    # Blank override token keeps the saved/config token only while the URL is
    # unchanged; the env GOPEED_TOKEN only applies to the env GOPEED_URL origin.
    token = _secret_for_override(overrides, raw, "gopeed_url", "gopeed_token", raw.get("gopeed_url") or GOPEED_URL, _env_gopeed_token_for(url), normalize=normalize_gopeed_url)
    username = str(overrides.get("gopeed_username") if overrides.get("gopeed_username") is not None else raw.get("gopeed_username") or "").strip()
    download_path = str(overrides.get("gopeed_download_path") if overrides.get("gopeed_download_path") is not None else raw.get("gopeed_download_path") or DEFAULT_GOPEED_DOWNLOAD_PATH).strip()
    data = {"url": url, "username": username, "download_path": download_path, "token_set": bool(token)}
    if include_secret:
        data["token"] = token
    return data


def gopeed_headers(conn):
    headers = {"Content-Type": "application/json"}
    if conn.get("token"):
        headers["X-Api-Token"] = conn["token"]
    return headers


async def gopeed_api(endpoint, method="GET", data=None):
    conn = await gopeed_connection_settings(include_secret=True)
    base_url = conn["url"].rstrip("/")
    url = f"{base_url}/{endpoint.lstrip('/')}"
    headers = gopeed_headers(conn)
    async with aiohttp.ClientSession() as session:
        try:
            if method == "GET":
                async with session.get(url, headers=headers, timeout=15) as resp:
                    return await resp.json()
            if method == "POST":
                async with session.post(url, headers=headers, json=data, timeout=20) as resp:
                    return await resp.json()
            if method == "PUT":
                async with session.put(url, headers=headers, json=data, timeout=20) as resp:
                    return await resp.json()
            if method == "DELETE":
                async with session.delete(url, headers=headers, timeout=20) as resp:
                    if resp.status in (200, 204):
                        try:
                            return await resp.json()
                        except Exception:
                            return {"code": 0}
                    return {"code": resp.status, "error": f"HTTP {resp.status}"}
        except Exception as exc:
            return {"error": str(exc)}
    return {"error": f"Unsupported method {method}"}


async def test_gopeed_connection(overrides=None):
    conn = await gopeed_connection_settings(include_secret=True, overrides=overrides or {})
    url = f"{conn['url'].rstrip('/')}/config"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=gopeed_headers(conn), timeout=10) as resp:
                text = await resp.text()
                try:
                    payload = json.loads(text)
                except Exception:
                    payload = {"raw": text[:200]}
                ok = resp.status == 200 and isinstance(payload, dict) and payload.get("code") in (0, None)
                data = payload.get("data") if isinstance(payload, dict) else None
                return {
                    "ok": ok,
                    "http_status": resp.status,
                    "url": conn["url"],
                    "username": conn.get("username") or "",
                    "token_set": bool(conn.get("token")),
                    "configured_download_path": conn.get("download_path") or "",
                    "gopeed_download_dir": data.get("downloadDir") if isinstance(data, dict) else None,
                    "message": "连接成功" if ok else (payload.get("msg") or payload.get("error") or f"HTTP {resp.status}" if isinstance(payload, dict) else f"HTTP {resp.status}"),
                }
    except Exception as exc:
        return {"ok": False, "url": conn["url"], "username": conn.get("username") or "", "token_set": bool(conn.get("token")), "configured_download_path": conn.get("download_path") or "", "error": str(exc), "message": str(exc)}


def normalize_jellyfin_url(url):
    return str(url or "").strip().rstrip("/")


async def jellyfin_connection_settings(include_secret=False, overrides=None):
    raw = await load_json(SETTINGS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    overrides = overrides or {}
    url = normalize_jellyfin_url(overrides.get("jellyfin_url") if overrides.get("jellyfin_url") is not None else raw.get("jellyfin_url") or "")
    api_key = _secret_for_override(overrides, raw, "jellyfin_url", "jellyfin_api_key", raw.get("jellyfin_url") or "", normalize=normalize_jellyfin_url)
    enabled = bool(overrides.get("jellyfin_enabled") if overrides.get("jellyfin_enabled") is not None else raw.get("jellyfin_enabled", False))
    data = {"enabled": enabled, "url": url, "api_key_set": bool(api_key)}
    if include_secret:
        data["api_key"] = api_key
    return data


def jellyfin_headers(conn):
    headers = {"Accept": "application/json"}
    if conn.get("api_key"):
        # Jellyfin 12 no longer accepts X-Emby-Token for this API-key flow.
        headers["Authorization"] = f'MediaBrowser Token="{conn["api_key"]}"'
    return headers


def normalize_library_code_text(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def jellyfin_item_matches_code(item, code):
    code = str(code or "").upper().strip()
    if not code:
        return False
    compact = normalize_library_code_text(code)
    fields = [
        item.get("Name"), item.get("OriginalTitle"), item.get("SortName"),
        item.get("Path"), item.get("FileName"), item.get("Overview"),
    ]
    provider_ids = item.get("ProviderIds")
    if isinstance(provider_ids, dict):
        fields.extend(provider_ids.values())
    for value in fields:
        text = str(value or "").upper()
        if code in text or (compact and compact in normalize_library_code_text(text)):
            return True
    return False


async def test_jellyfin_connection(overrides=None):
    conn = await jellyfin_connection_settings(include_secret=True, overrides=overrides or {})
    if not conn.get("url"):
        return {"ok": False, "url": "", "api_key_set": bool(conn.get("api_key")), "message": "请填写 Jellyfin URL"}
    if not conn.get("api_key"):
        return {"ok": False, "url": conn["url"], "api_key_set": False, "message": "请填写 Jellyfin API Key"}
    url = f"{conn['url']}/System/Info"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=jellyfin_headers(conn), timeout=10) as resp:
                text = await resp.text()
                try:
                    payload = json.loads(text) if text else {}
                except Exception:
                    payload = {"raw": text[:200]}
                ok = resp.status == 200 and isinstance(payload, dict)
                return {
                    "ok": ok,
                    "http_status": resp.status,
                    "url": conn["url"],
                    "api_key_set": bool(conn.get("api_key")),
                    "server_name": payload.get("ServerName") or payload.get("LocalAddress") if isinstance(payload, dict) else None,
                    "version": payload.get("Version") if isinstance(payload, dict) else None,
                    "message": "连接成功" if ok else f"HTTP {resp.status}",
                }
    except Exception as exc:
        return {"ok": False, "url": conn["url"], "api_key_set": bool(conn.get("api_key")), "error": str(exc), "message": str(exc)}


async def jellyfin_search_code(code):
    conn = await jellyfin_connection_settings(include_secret=True)
    if not conn.get("enabled") or not conn.get("url") or not conn.get("api_key"):
        return {"code": code, "in_jellyfin": False, "disabled": True}
    params = {
        "Recursive": "true",
        "SearchTerm": str(code or "").upper(),
        "IncludeItemTypes": "Movie,Video",
        "Fields": "Path,ProviderIds,OriginalTitle,SortName",
        "Limit": "20",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{conn['url']}/Items", headers=jellyfin_headers(conn), params=params, timeout=12) as resp:
                if resp.status != 200:
                    return {"code": code, "in_jellyfin": False, "error": f"HTTP {resp.status}"}
                payload = await resp.json()
    except Exception as exc:
        return {"code": code, "in_jellyfin": False, "error": str(exc)}
    items = payload.get("Items", []) if isinstance(payload, dict) else []
    for item in items:
        if isinstance(item, dict) and jellyfin_item_matches_code(item, code):
            return {"code": code, "in_jellyfin": True, "item_id": item.get("Id"), "item_name": item.get("Name")}
    return {"code": code, "in_jellyfin": False}


async def jellyfin_codes_presence(codes):
    unique = []
    seen = set()
    for code in codes or []:
        c = str(code or "").upper().strip()
        if c and c not in seen:
            seen.add(c)
            unique.append(c)
    if not unique:
        return {}
    conn = await jellyfin_connection_settings(include_secret=True)
    if not conn.get("enabled") or not conn.get("url") or not conn.get("api_key"):
        return {c: {"in_jellyfin": False, "disabled": True} for c in unique}
    results = await asyncio.gather(*(jellyfin_search_code(c) for c in unique))
    return {str(r.get("code") or "").upper(): r for r in results if isinstance(r, dict)}


def parse_size_to_bytes(size_str):
    m = re.search(r"([\d.]+)\s*([KMGT])", str(size_str or ""), re.I)
    if not m:
        return 0
    val, unit = float(m.group(1)), m.group(2).upper()
    return int(val * {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}.get(unit, 1))


def format_size(n):
    try:
        n = float(n or 0)
    except Exception:
        n = 0.0
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} PB"


async def selected_download_client(override=None):
    if override is not None:
        client = str(override or "").lower()
        if client in {"gopeed", "qbittorrent", "aria2"}:
            return client
    settings = await get_settings()
    client = str(settings.get("download_client") or "gopeed").lower()
    return client if client in {"gopeed", "qbittorrent", "aria2"} else "gopeed"


def normalize_base_url(url, default=""):
    return str(url or default).strip().rstrip("/")


async def qbittorrent_connection_settings(include_secret=False, overrides=None):
    raw = await load_json(SETTINGS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    overrides = overrides or {}
    saved_url = raw.get("qbittorrent_url") or "http://192.168.8.88:8080"
    password = _secret_for_override(overrides, raw, "qbittorrent_url", "qbittorrent_password", saved_url)
    data = {
        "url": normalize_base_url(overrides.get("qbittorrent_url") or saved_url),
        "username": str(overrides.get("qbittorrent_username") if overrides.get("qbittorrent_username") is not None else raw.get("qbittorrent_username") or "").strip(),
        "download_path": str(overrides.get("qbittorrent_download_path") if overrides.get("qbittorrent_download_path") is not None else raw.get("qbittorrent_download_path") or "/downloads").strip(),
        "password_set": bool(password),
    }
    if include_secret:
        data["password"] = password
    return data


async def aria2_connection_settings(include_secret=False, overrides=None):
    raw = await load_json(SETTINGS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    overrides = overrides or {}
    saved_url = raw.get("aria2_url") or "http://192.168.8.88:6800/jsonrpc"
    secret = _secret_for_override(overrides, raw, "aria2_url", "aria2_secret", saved_url)
    data = {
        "url": str(overrides.get("aria2_url") or saved_url).strip(),
        "download_path": str(overrides.get("aria2_download_path") if overrides.get("aria2_download_path") is not None else raw.get("aria2_download_path") or "/downloads").strip(),
        "secret_set": bool(secret),
    }
    if include_secret:
        data["secret"] = secret
    return data


_QB_HASH_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_ARIA2_GID_RE = re.compile(r"^[0-9a-fA-F]{16}$")
_GOPEED_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_task_id(client, task_id):
    """Validate a user-supplied downloader task id for ``client``.

    qBittorrent: a single v1/v2 info-hash (so 'all' or 'h1|h2' are refused),
    Aria2: a 16-hex GID, Gopeed: [A-Za-z0-9_-]{1,64}.
    """
    value = str(task_id or "").strip()
    pattern = {"qbittorrent": _QB_HASH_RE, "aria2": _ARIA2_GID_RE, "gopeed": _GOPEED_ID_RE}.get(str(client or "").lower())
    if pattern is None or not pattern.fullmatch(value):
        raise ValueError("无效的任务 ID")
    return value


def _qb_hashes_problem(endpoint, data):
    """Central guard: torrents/* calls may only target explicit info-hashes."""
    if not str(endpoint or "").lstrip("/").startswith("torrents/") or not isinstance(data, dict):
        return None
    for key in ("hashes", "hash"):
        if key in data:
            parts = str(data.get(key) or "").split("|")
            if not parts or any(not _QB_HASH_RE.fullmatch(part) for part in parts):
                return "无效的任务 ID"
    return None


async def qbittorrent_session(conn):
    """Logged-in aiohttp session; closed again (and the error raised) on failure."""
    session = aiohttp.ClientSession()
    try:
        if conn.get("username") or conn.get("password"):
            url = f"{conn['url']}/api/v2/auth/login"
            data = {"username": conn.get("username") or "", "password": conn.get("password") or ""}
            async with session.post(url, data=data, timeout=10) as resp:
                status = resp.status
                text = await resp.text()
            # qBittorrent Web API commonly returns 200 "Ok.", 200 "Ok", or 204 No Content
            # for successful login depending on version/config. Treat all as success.
            ok_text = text.strip().lower().rstrip(".")
            if status not in (200, 204) or ok_text not in {"ok", ""}:
                raise RuntimeError(f"qBittorrent login failed: HTTP {status} {text[:120]}")
    except BaseException:
        await session.close()
        raise
    return session


async def qbittorrent_api(endpoint, method="GET", data=None, overrides=None):
    problem = _qb_hashes_problem(endpoint, data)
    if problem:
        return {"error": problem}
    conn = await qbittorrent_connection_settings(include_secret=True, overrides=overrides or {})
    try:
        session = await qbittorrent_session(conn)
    except Exception as exc:
        return {"error": str(exc) or exc.__class__.__name__}
    try:
        url = f"{conn['url']}/api/v2/{endpoint.lstrip('/')}"
        if method == "GET":
            async with session.get(url, params=data or None, timeout=15) as resp:
                text = await resp.text()
                if resp.status != 200:
                    return {"error": f"HTTP {resp.status}: {text[:200]}"}
                try:
                    return json.loads(text) if text else {"ok": True}
                except Exception:
                    return {"text": text}
        if method == "POST":
            async with session.post(url, data=data or {}, timeout=20) as resp:
                text = await resp.text()
                if resp.status not in (200, 204):
                    return {"error": f"HTTP {resp.status}: {text[:200]}"}
                return {"ok": True, "text": text}
    except Exception as exc:
        return {"error": str(exc) or exc.__class__.__name__}
    finally:
        await session.close()
    return {"error": f"Unsupported method {method}"}


async def aria2_rpc(method, params=None, overrides=None):
    conn = await aria2_connection_settings(include_secret=True, overrides=overrides or {})
    params = list(params or [])
    if conn.get("secret"):
        params.insert(0, f"token:{conn['secret']}")
    payload = {"jsonrpc": "2.0", "id": "javmaster", "method": method, "params": params}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(conn["url"], json=payload, timeout=15) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text)
                except Exception:
                    data = {"raw": text[:200]}
                if resp.status != 200 or data.get("error"):
                    return {"error": data.get("error") or f"HTTP {resp.status}: {text[:200]}"}
                return data.get("result")
    except Exception as exc:
        return {"error": str(exc)}


async def test_qbittorrent_connection(overrides=None):
    conn = await qbittorrent_connection_settings(include_secret=True, overrides=overrides or {})
    version = await qbittorrent_api("app/version", overrides=overrides or {})
    ok = not (isinstance(version, dict) and version.get("error"))
    version_text = version.get("text") if isinstance(version, dict) else version
    return {"ok": ok, "url": conn["url"], "username": conn.get("username") or "", "password_set": bool(conn.get("password")), "configured_download_path": conn.get("download_path") or "", "version": version_text if ok else None, "message": "连接成功" if ok else version.get("error", "unknown")}


async def test_aria2_connection(overrides=None):
    conn = await aria2_connection_settings(include_secret=True, overrides=overrides or {})
    version = await aria2_rpc("aria2.getVersion", overrides=overrides or {})
    ok = not (isinstance(version, dict) and version.get("error"))
    return {"ok": ok, "url": conn["url"], "secret_set": bool(conn.get("secret")), "configured_download_path": conn.get("download_path") or "", "version": version if ok else None, "message": "连接成功" if ok else version.get("error", "unknown")}


async def get_config_summary():
    client = await selected_download_client()
    if client == "gopeed":
        res = await gopeed_api("config")
        data = res.get("data") if isinstance(res, dict) else None
        if not isinstance(data, dict):
            return {"ok": False, "client": client, "error": (res or {}).get("error") or (res or {}).get("msg") or "unknown"}
        bt = (data.get("protocolConfig") or {}).get("bt") or {}
        return {"ok": True, "client": client, "downloadDir": data.get("downloadDir"), "maxRunning": data.get("maxRunning"), "bt": {"listenPort": bt.get("listenPort"), "seedKeep": bt.get("seedKeep"), "seedRatio": bt.get("seedRatio"), "seedTime": bt.get("seedTime")}}
    if client == "qbittorrent":
        return await test_qbittorrent_connection()
    if client == "aria2":
        return await test_aria2_connection()
    return {"ok": False, "client": client, "error": "unsupported client"}


ARIA2_TASK_KEYS = ["gid", "status", "totalLength", "completedLength", "downloadSpeed", "uploadSpeed", "connections", "numSeeders", "files", "bittorrent", "dir", "infoHash", "following", "followedBy"]


def _api_failed(res):
    return isinstance(res, dict) and bool(res.get("error"))


async def list_tasks(status="running", download_client=None, strict=False):
    """List downloader tasks. ``strict`` raises instead of returning [] when the
    downloader cannot be reached, so callers can tell "empty" from "offline"."""
    client = await selected_download_client(download_client)

    def _fail(res):
        if strict:
            raise RuntimeError(f"{client} 连接失败: {(res or {}).get('error') if isinstance(res, dict) else res}")
        return []

    if client == "gopeed":
        statuses = ["done"] if status == "done" else ["running", "pause", "wait", "ready"]
        out = []
        seen = set()
        for st in statuses:
            res = await gopeed_api(f"tasks?status={st}")
            if _api_failed(res) or not isinstance(res, dict):
                if strict:
                    return _fail(res)
                continue
            data = res.get("data", [])
            if not isinstance(data, list):
                continue
            for task in data:
                key = task.get("id") or id(task)
                if key not in seen:
                    seen.add(key); out.append(task)
        return out
    if client == "qbittorrent":
        data = await qbittorrent_api("torrents/info")
        if not isinstance(data, list):
            return _fail(data)
        if status == "done":
            return [t for t in data if float(t.get("progress") or 0) >= 1]
        return [t for t in data if float(t.get("progress") or 0) < 1]
    if client == "aria2":
        if status == "running":
            active = await aria2_rpc("aria2.tellActive", [ARIA2_TASK_KEYS])
            waiting = await aria2_rpc("aria2.tellWaiting", [0, 100, ARIA2_TASK_KEYS])
            if strict and (not isinstance(active, list) or not isinstance(waiting, list)):
                return _fail(active if not isinstance(active, list) else waiting)
            rows = []
            if isinstance(active, list): rows += active
            if isinstance(waiting, list): rows += [x for x in waiting if x.get("status") in {"active", "waiting", "paused"}]
            return rows
        stopped = await aria2_rpc("aria2.tellStopped", [0, 1000, ARIA2_TASK_KEYS])
        if not isinstance(stopped, list):
            return _fail(stopped)
        # A .torrent URL first completes as a metadata download whose
        # ``followedBy`` points at the real BT task; that row is not a download.
        return [x for x in stopped if x.get("status") == "complete" and not x.get("followedBy")]
    return []


async def delete_task(task_id, force=True):
    client = await selected_download_client()
    try:
        task_id = validate_task_id(client, task_id)
    except ValueError as exc:
        return {"error": str(exc)}
    if client == "gopeed":
        return await gopeed_api(f"tasks/{quote(task_id, safe='')}?force={str(force).lower()}", method="DELETE")
    if client == "qbittorrent":
        return await qbittorrent_api("torrents/delete", method="POST", data={"hashes": task_id, "deleteFiles": "true" if force else "false"})
    if client == "aria2":
        method = "aria2.removeDownloadResult" if not force else "aria2.forceRemove"
        return await aria2_rpc(method, [task_id])
    return {"error": "unsupported client"}


async def pause_task(task_id):
    client = await selected_download_client()
    if not str(task_id or "").strip():
        return {"error": "missing task id"}
    try:
        task_id = validate_task_id(client, task_id)
    except ValueError as exc:
        return {"error": str(exc)}
    if client == "gopeed":
        res = await gopeed_api(f"tasks/{quote(task_id, safe='')}/pause", method="PUT")
        if isinstance(res, dict) and res.get("error"):
            post_res = await gopeed_api(f"tasks/{quote(task_id, safe='')}/pause", method="POST")
            return post_res if not (isinstance(post_res, dict) and post_res.get("error")) else res
        return res
    if client == "qbittorrent":
        # qBittorrent Web API v5 renamed pause/resume to stop/start; older v4 uses pause/resume.
        res = await qbittorrent_api("torrents/pause", method="POST", data={"hashes": task_id})
        if isinstance(res, dict) and res.get("error") and ("404" in str(res.get("error")) or "Not Found" in str(res.get("error"))):
            return await qbittorrent_api("torrents/stop", method="POST", data={"hashes": task_id})
        return res
    if client == "aria2":
        return await aria2_rpc("aria2.forcePause", [task_id])
    return {"error": "unsupported client"}


async def resume_task(task_id):
    client = await selected_download_client()
    if not str(task_id or "").strip():
        return {"error": "missing task id"}
    try:
        task_id = validate_task_id(client, task_id)
    except ValueError as exc:
        return {"error": str(exc)}
    if client == "gopeed":
        res = await gopeed_api(f"tasks/{quote(task_id, safe='')}/continue", method="PUT")
        if isinstance(res, dict) and res.get("error"):
            post_res = await gopeed_api(f"tasks/{quote(task_id, safe='')}/continue", method="POST")
            return post_res if not (isinstance(post_res, dict) and post_res.get("error")) else res
        return res
    if client == "qbittorrent":
        # qBittorrent Web API v5 renamed pause/resume to stop/start; older v4 uses pause/resume.
        res = await qbittorrent_api("torrents/resume", method="POST", data={"hashes": task_id})
        if isinstance(res, dict) and res.get("error") and ("404" in str(res.get("error")) or "Not Found" in str(res.get("error"))):
            return await qbittorrent_api("torrents/start", method="POST", data={"hashes": task_id})
        return res
    if client == "aria2":
        return await aria2_rpc("aria2.unpause", [task_id])
    return {"error": "unsupported client"}


async def clear_done_tasks():
    tasks = await list_tasks("done")
    results = []
    for t in tasks:
        task_id = t.get("id") or t.get("hash") or t.get("gid")
        if not task_id:
            continue
        results.append({"id": task_id, "result": await delete_task(task_id, False)})
    return {"cleared": len(results), "results": results}


def aria2_task_name(t):
    bt = t.get("bittorrent") if isinstance(t.get("bittorrent"), dict) else {}
    info = bt.get("info") if isinstance(bt.get("info"), dict) else {}
    if info.get("name"):
        return info.get("name")
    files = t.get("files") if isinstance(t.get("files"), list) else []
    if files:
        return os.path.basename(files[0].get("path") or "") or files[0].get("path") or "未命名任务"
    return t.get("gid") or "未命名任务"


# Deliberately limited: a generic ABC-123 (or a codec) is not JAV evidence.
# A prefix counts only if it is a known studio below, or it appears in the
# user's own JavMaster records (code watchlist, actress works, resource state,
# bot tasks). Anything else stays unknown unless the downloader labels it JAV.
_JAV_TASK_PREFIXES = frozenset('''
 AARM ABF ABP ABS ABW ACHJ ADN AKDL ALDN AMBI APAA APNS ATFB ATID ATKD AVOP AVSA
 BAGR BBAN BBI BDA BIJN BLK BLOR CAWD CEAD CEMD CJOD CLOT CRNX DASD DASS DLDSS
 DOCP DSOD DVAJ DVDMS DVMM EBOD EKDV ERKR EYAN FADSS FCDSS FFT FSDSS FSET FSTU FWAY
 GQN GVH HALT HBAD HEYZO HMN HND HODV HOMA HTTM HUNTA HUNTB IENF IPX IPZ IPZZ
 JBD JJDA JRZE JUC JUFD JUFE JUL JUQ JUR JUVR JUX JYMA KAWD KBI KIRE KIWVR KTRA
 LUXU MADV MANX MBDD MDBK MDON MDTM MDVR MEK MEYD MFYD MGMJ MIAA MIAB MIAD MIBB
 MIDA MIDD MIDE MIDV MIFD MIHD MIKR MIMK MIRD MISM MIUM MIZD MKMP MMKS MMUS MNGS MOND
 MRSS MUDR MVG MVSD MXGS NACR NGOD NHDTB NKKD NMSL NNOD NSFS NSPS OAE OFES OFJE OKAX
 PBD PFES PPPD PPPE PRED PRWF PTES REBD REBDB ROYD RBK SAVR SCOP
 SDAB SDDE SDJS SDMF SDMU SDNM SGKI SHKD SIVR SIRO SKMJ SMJX SNIS SNOS SNYZ SONE
 SORA SPRD SSIS SSNI SSPD SSRE STARS START STKO SUPD TKTEK TPPN TTJK 
 VENX VRTM WAAA WANZ WAWA XRW XVSR YMDS YMSR YSN ZEX ZMAR ZZZA
'''.split())
# Tokens that look like codes but are encoding/format noise; never learned.
_NOT_JAV_PREFIXES = frozenset('AAC AC AVC BIT DD DDP DTS DV EAC FLAC HD HDR HEVC ISO MP MPEG TRUEHD UHD UTF WEB WEBDL WEBRIP'.split())
_RECORD_CODE_RE = re.compile(r'(?<![A-Z0-9])(\d{0,4})([A-Z]{2,8})-\d{2,6}(?![0-9])')
_TASK_CODE_RE = re.compile(r'(?<![A-Z0-9])(\d{0,4})([A-Z]{2,8})[- ]?\d{3,5}(?:CH|[CU])?(?![A-Z0-9])')
_learned_prefix_cache = {'key': None, 'prefixes': frozenset()}


def _learned_jav_prefixes():
    """Code prefixes from the user's own records, re-read only when a file changes."""
    files = (WATCHLIST_FILE, ACTRESS_WATCHLIST_FILE, RESOURCE_STATE_FILE, BOT_TASKS_FILE)
    key = []
    for path in files:
        try:
            state = os.stat(path)
            key.append((path, state.st_mtime_ns, state.st_size))
        except OSError:
            key.append((path, None, None))
    key = tuple(key)
    if _learned_prefix_cache['key'] == key:
        return _learned_prefix_cache['prefixes']
    prefixes = set()
    for path, mtime, _ in key:
        if mtime is None:
            continue
        try:
            with open(path, encoding='utf-8', errors='ignore') as handle:
                text = handle.read().upper()
        except OSError:
            continue
        for digits, letters in _RECORD_CODE_RE.findall(text):
            if letters not in _NOT_JAV_PREFIXES:
                prefixes.add(letters)
                if digits:
                    prefixes.add(digits + letters)
    result = frozenset(prefixes)
    _learned_prefix_cache.update(key=key, prefixes=result)
    return result


def _jav_prefix_evidence(name):
    learned = None
    for match in _TASK_CODE_RE.finditer(name):
        digits, letters = match.groups()
        if letters in _JAV_TASK_PREFIXES:
            return '已知 JAV 番号前缀'
        if learned is None:
            learned = _learned_jav_prefixes()
        if letters in learned or (digits and digits + letters in learned):
            return '番号前缀见于你的关注/资源记录'
    return None


# ---------------------------------------------------------------------------
# Tasks created by JavMaster. Every task JavMaster pushes is a JAV download, so
# it is remembered here (task id, BT info-hash, source link) and, for
# qBittorrent, also tagged in the downloader. Classification trusts this
# registry before any name heuristics.
# ---------------------------------------------------------------------------
_BTIH_RE = re.compile(r'xt=urn:btih:([0-9A-Za-z]{32,40})', re.I)
_registry_cache: dict = {'key': None, 'data': None}
_REGISTRY_CAP = 5000


def normalize_infohash(value):
    value = str(value or '').strip()
    if re.fullmatch(r'[0-9a-fA-F]{40}', value):
        return value.lower()
    if re.fullmatch(r'[A-Za-z2-7]{32}', value):
        try:
            return base64.b32decode(value.upper()).hex()
        except Exception:
            return ''
    return ''


def infohash_from_link(link):
    match = _BTIH_RE.search(str(link or ''))
    return normalize_infohash(match.group(1)) if match else ''


def _empty_registry():
    return {'version': 1, 'ids': {}, 'hashes': {}, 'links': {}}


def _javmaster_registry():
    """Registry + legacy bot task ids, cached by file mtime (sync; cheap)."""
    key = []
    for path in (JAVMASTER_TASKS_FILE, BOT_TASKS_FILE):
        try:
            st = os.stat(path)
            key.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            key.append((path, None, None))
    key = tuple(key)
    if _registry_cache['key'] == key and _registry_cache['data'] is not None:
        return _registry_cache['data']
    reg = _load_json_sync(JAVMASTER_TASKS_FILE, _empty_registry())
    if not isinstance(reg, dict):
        reg = _empty_registry()
    ids = set(str(k) for k in (reg.get('ids') or {}))
    hashes = set(str(k).lower() for k in (reg.get('hashes') or {}))
    links = set(str(k) for k in (reg.get('links') or {}))
    legacy = _load_json_sync(BOT_TASKS_FILE, {})
    if isinstance(legacy, list):
        legacy = {str(x): '' for x in legacy}
    if isinstance(legacy, dict):
        for task_id in legacy:
            task_id = str(task_id or '').strip()
            # Old bot rows sometimes stored the code itself as the key.
            if task_id and not CODE_RE.fullmatch(task_id.upper()):
                ids.add(task_id)
                if normalize_infohash(task_id):
                    hashes.add(normalize_infohash(task_id))
    data = {'ids': ids, 'hashes': hashes, 'links': links}
    _registry_cache.update(key=key, data=data)
    return data


def _task_identity(task, client):
    """(ids, infohashes, links, tags) a downloader reports for one task."""
    ids, hashes, links, tags = set(), set(), set(), set()
    if not isinstance(task, dict):
        return ids, hashes, links, tags
    for key in ('id', 'gid', 'following', 'hash'):
        if task.get(key):
            ids.add(str(task[key]))
    for key in ('hash', 'infohash_v1', 'infoHash'):
        h = normalize_infohash(task.get(key))
        if h:
            hashes.add(h)
    for key in ('magnet_uri',):
        h = infohash_from_link(task.get(key))
        if h:
            hashes.add(h)
    meta = task.get('meta') if isinstance(task.get('meta'), dict) else {}
    req = meta.get('req') if isinstance(meta.get('req'), dict) else {}
    if req.get('url'):
        links.add(str(req['url']))
        h = infohash_from_link(req['url'])
        if h:
            hashes.add(h)
    res = meta.get('res') if isinstance(meta.get('res'), dict) else {}
    h = normalize_infohash(res.get('hash'))
    if h:
        hashes.add(h)
    raw_tags = task.get('tags') or ''
    for item in (raw_tags if isinstance(raw_tags, (list, tuple, set)) else [raw_tags]):
        tags.update(t.strip().lower() for t in re.split(r'[,;]', str(item)) if t.strip())
    labels = req.get('labels') if isinstance(req.get('labels'), dict) else {}
    if labels.get('creator'):
        tags.add(str(labels['creator']).lower())
    return ids, hashes, links, tags


def is_javmaster_task(task, client):
    ids, hashes, links, tags = _task_identity(task, client)
    if JAVMASTER_TASK_TAG.lower() in tags:
        return True
    reg = _javmaster_registry()
    return bool(ids & reg['ids'] or hashes & reg['hashes'] or links & reg['links'])


async def record_javmaster_task(client, *, task_id=None, infohash=None, link=None, code=None, task=None):
    """Remember a task JavMaster created so it is always classified as JAV."""
    ids, hashes, links, _ = _task_identity(task or {}, client)
    if task_id:
        ids.add(str(task_id))
    h = normalize_infohash(infohash) or infohash_from_link(link)
    if h:
        hashes.add(h)
    if link:
        links.add(str(link))
    if not (ids or hashes or links):
        return None
    entry = {'client': client, 'code': str(code or '').upper(), 'ts': int(time.time())}

    def _apply(reg):
        if not isinstance(reg, dict):
            reg = _empty_registry()
        for section, values in (('ids', ids), ('hashes', hashes), ('links', links)):
            bucket = reg.setdefault(section, {})
            for value in values:
                bucket[value] = dict(entry)
            if len(bucket) > _REGISTRY_CAP:
                keep = sorted(bucket.items(), key=lambda kv: int((kv[1] or {}).get('ts') or 0), reverse=True)[:_REGISTRY_CAP]
                reg[section] = dict(keep)
        return reg

    return await update_json(JAVMASTER_TASKS_FILE, _empty_registry(), _apply)


def classify_task_media(task, client):
    """Read-only, conservative task classification shared by UI and scrape guard.

    Tasks JavMaster itself created are always JAV. Otherwise explicit
    category/tag labels win; conflicting labels fail closed. Naming hints
    distinguish ordinary media before checking a bounded studio allowlist.
    No URLs, arbitrary directory names, or generic letter-number codes are trusted.
    """
    if is_javmaster_task(task, client):
        return {'media_type': 'jav', 'media_type_reason': '由 JavMaster 创建的任务', 'jav_scrape_eligible': True}
    labels = []
    for key in ('category', 'tags'):
        value = task.get(key) or []
        values = value if isinstance(value, (list, tuple, set)) else [value]
        for item in values:
            labels.extend(re.split(r'[,;\s/]+', str(item).lower()))
    jav_label = bool(set(labels) & {'jav', '日本成人', '日本av'})
    ordinary_label = bool(set(labels) & {'tv', 'movies', 'movie', 'tv-sonarr', 'sonarr', 'radarr', '电视剧', '电影', '剧集', '动漫', 'anime'})
    if client == 'aria2':
        name = aria2_task_name(task)
    else:
        meta = task.get('meta') or {}
        name = task.get('name') or ((meta.get('res') or {}).get('name') if isinstance(meta, dict) else '') or ''
    name = str(name).upper()
    if jav_label and ordinary_label:
        kind, reason = 'unknown', '下载器分类/标签冲突'
    elif ordinary_label:
        kind, reason = 'tv_movie', '下载器影视分类/标签'
    elif jav_label:
        kind, reason = 'jav', '下载器明确 JAV 分类/标签'
    elif re.search(r'(?<![A-Z0-9])S\d{1,2}(?:E\d{1,3})?(?![A-Z0-9])|(?<![A-Z0-9])\d{1,2}X\d{2}(?!\d)|第\s*\d+\s*[季集]', name):
        kind, reason = 'tv_movie', '季/集命名'
    elif re.search(r'(?<![A-Z0-9])(?:19\d{2}|20\d{2})(?![A-Z0-9])', name):
        kind, reason = 'tv_movie', '影视年份命名（推断）'
    elif re.search(r'(?<![A-Z0-9])FC2[-_ ]?(?:PPV[-_ ]?)?\d{5,9}(?![A-Z0-9])', name):
        kind, reason = 'jav', '已知 JAV 番号前缀'
    elif evidence := _jav_prefix_evidence(name):
        kind, reason = 'jav', evidence
    else:
        kind, reason = 'unknown', '没有足够的分类证据'
    return {'media_type': kind, 'media_type_reason': reason, 'jav_scrape_eligible': kind == 'jav'}


async def task_display_rows(status="running", download_client=None, strict=False):
    client = await selected_download_client(download_client)
    tasks = await list_tasks(status, client, strict=strict) if strict else await list_tasks(status, client)
    rows = []
    for t in tasks:
        if client == "gopeed":
            task_id = t.get("id")
            detail_resp = await gopeed_api(f"tasks/{quote(str(task_id), safe='')}") if task_id else {}
            stats_resp = await gopeed_api(f"tasks/{quote(str(task_id), safe='')}/stats") if task_id else {}
            # A task deleted meanwhile answers data:null; never let it break the list.
            detail = (detail_resp.get("data") if isinstance(detail_resp, dict) else None) or {}
            stats = (stats_resp.get("data") if isinstance(stats_resp, dict) else None) or {}
            if not isinstance(detail, dict):
                detail = {}
            if not isinstance(stats, dict):
                stats = {}
            progress = detail.get("progress") or t.get("progress") or {}
            meta = detail.get("meta") or t.get("meta") or {}
            total = ((meta.get("res") or {}).get("size") or 0)
            downloaded = progress.get("downloaded", 0) or 0
            name = t.get("name") or detail.get("name") or "未命名任务"
            pct = round(downloaded / total * 100, 1) if total else 0
            rows.append({"id": task_id, "name": name, "short_name": name[:120], "status": detail.get("status") or t.get("status") or status, "progress": pct, "progress_text": f"{pct}% ({format_size(downloaded)} / {format_size(total)})", "download_speed_text": format_size(progress.get("speed", 0)) + "/s", "upload_speed_text": format_size(progress.get("uploadSpeed", 0)) + "/s", "downloaded_text": format_size(downloaded), "total_size_text": format_size(total), "active_peers": stats.get("activePeers", 0) or 0, "total_peers": stats.get("totalPeers", 0) or 0, "client": client})
        elif client == "qbittorrent":
            total = int(t.get("size") or 0); downloaded = int(float(t.get("progress") or 0) * total); pct = round(float(t.get("progress") or 0) * 100, 1)
            rows.append({"id": t.get("hash"), "name": t.get("name") or "未命名任务", "short_name": (t.get("name") or "未命名任务")[:120], "status": t.get("state") or status, "progress": pct, "progress_text": f"{pct}% ({format_size(downloaded)} / {format_size(total)})", "download_speed_text": format_size(t.get("dlspeed", 0)) + "/s", "upload_speed_text": format_size(t.get("upspeed", 0)) + "/s", "downloaded_text": format_size(downloaded), "total_size_text": format_size(total), "active_peers": t.get("num_leechs", 0) or 0, "total_peers": t.get("num_seeds", 0) or 0, "client": client})
        elif client == "aria2":
            total = int(t.get("totalLength") or 0); downloaded = int(t.get("completedLength") or 0); pct = round(downloaded / total * 100, 1) if total else 0; name = aria2_task_name(t)
            rows.append({"id": t.get("gid"), "name": name, "short_name": name[:120], "status": t.get("status") or status, "progress": pct, "progress_text": f"{pct}% ({format_size(downloaded)} / {format_size(total)})", "download_speed_text": format_size(t.get("downloadSpeed", 0)) + "/s", "upload_speed_text": format_size(t.get("uploadSpeed", 0)) + "/s", "downloaded_text": format_size(downloaded), "total_size_text": format_size(total), "active_peers": t.get("connections", 0) or 0, "total_peers": t.get("numSeeders", 0) or 0, "client": client})
        if client in {'gopeed', 'qbittorrent', 'aria2'}:
            rows[-1].update(classify_task_media((detail or t) if client == 'gopeed' else t, client))
    return rows


def _download_completion_key(row):
    tid = str(row.get("id") or "").strip()
    name = str(row.get("name") or "").strip()
    client = str(row.get("client") or "").strip()
    if tid:
        return f"{client}:{tid}"
    return f"{client}:name:{hashlib.sha1(name.encode('utf-8')).hexdigest()}"


async def check_download_completion_notifications():
    """Detect newly completed tasks for the active downloader.

    The first run per downloader only records a baseline so old completed rows do
    not spam Discord. Later runs return only newly completed task rows.
    """
    settings = await get_settings()
    enabled = bool(settings.get("download_completion_notify_enabled", True))
    client = await selected_download_client()
    try:
        # strict: an unreachable downloader must not look like "no done tasks",
        # otherwise the first baseline is empty and everything is announced later.
        rows = await task_display_rows("done", client, strict=True)
    except Exception as exc:
        def _record_error(state):
            if not isinstance(state, dict):
                return None
            cs = state.setdefault("download_completion_notify", {}).setdefault("clients", {}).setdefault(client, {"initialized": False, "seen": {}})
            cs["last_error"] = str(exc)
            return None
        await update_json(RESOURCE_STATE_FILE, {}, _record_error)
        state = await get_resource_state()
        cs = ((state.get("download_completion_notify") or {}).get("clients") or {}).get(client) or {}
        return {"enabled": enabled, "client": client, "initialized": bool(cs.get("initialized")), "new": [], "error": str(exc)}
    now = int(time.time())
    current = {_download_completion_key(r): r for r in rows}
    outcome = {}

    def _apply(state):
        if not isinstance(state, dict):
            state = {}
        clients = state.setdefault("download_completion_notify", {}).setdefault("clients", {})
        client_state = clients.setdefault(client, {"initialized": False, "seen": {}})
        seen = client_state.get("seen") if isinstance(client_state.get("seen"), dict) else {}
        if not client_state.get("initialized"):
            client_state["seen"] = {k: now for k in current}
            client_state["initialized"] = True
            client_state["last_checked"] = now
            client_state.pop("last_error", None)
            outcome.update(initialized=False, new=[])
            return state
        new_rows = [row for key, row in current.items() if key not in seen]
        for key in current:
            seen[key] = now
        if len(seen) > _COMPLETION_SEEN_CAP:
            # Never drop a key that is still in the done list (that would
            # re-announce it next minute); only forget tasks that left it.
            old = sorted(((k, v) for k, v in seen.items() if k not in current), key=lambda kv: int(kv[1] or 0), reverse=True)
            keep = max(0, _COMPLETION_SEEN_CAP - len(current))
            seen = {**dict(old[:keep]), **{k: now for k in current}}
        client_state["seen"] = seen
        client_state["last_checked"] = now
        client_state.pop("last_error", None)
        outcome.update(initialized=True, new=new_rows)
        return state

    await update_json(RESOURCE_STATE_FILE, {}, _apply)
    return {"enabled": enabled, "client": client, "initialized": outcome.get("initialized", True), "new": outcome.get("new", []), "baseline_count": len(current)}


MEDIA_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.rmvb', '.wmv', '.mov', '.flv', '.ts', '.webm', '.iso'}
def _env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# Main-video selection for JAV scraping: the chosen video (or the full set of
# parts cd1/cd2…, A/B/C…) must hold at least this share of the task's bytes.
SCRAPE_MAIN_VIDEO_RATIO = min(0.99, max(0.5, _env_float("SCRAPE_MAIN_VIDEO_RATIO", 0.9)))
# Absolute floor so a folder that only holds an ad clip is never "scraped".
# Clamped to >= 100 MB so a misconfigured env can never make ad clips "main videos".
MIN_SCRAPE_VIDEO_BYTES = max(100 * 1024 * 1024, int(_env_float("SCRAPE_MIN_VIDEO_MB", 300) * 1024 * 1024))


def _is_under(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except Exception:
        return False


def _container_to_scraper_path(path):
    path = str(path or '').replace('\\', '/').strip()
    if path.startswith('/video/') or path == '/video':
        path = '/downloads' + path[len('/video'):]
    if path.startswith('/app/Downloads/video/') or path == '/app/Downloads/video':
        path = '/downloads' + path[len('/app/Downloads/video'):]
    if path.startswith('/downloads/') or path == '/downloads':
        return '/data' + path[len('/downloads'):]
    if path.startswith('/data/') or path == '/data':
        return path
    return path


def _download_path_exists(path):
    try:
        return Path(path).exists()
    except Exception:
        return False


def _resolve_existing_download_source(path):
    """Normalize downloader paths to JavMaster /downloads without crossing output boundaries.

    Source must be the real completed task folder/file reported by the downloader,
    e.g. /video/SNOS-239 -> /downloads/SNOS-239. Output/holding folders such as
    toBeSorted and JAV_Sorted are never searched as source fallbacks.
    """
    normalized = _safe_download_path(path)
    if not _download_path_exists(normalized):
        raise ValueError(f'下载任务源文件夹不存在，已拒绝越界查找: {normalized}')
    return normalized


OUTPUT_DIR_NAMES = {'JAV_Sorted', 'MDC_Failed', 'toBeSorted', 'Chinese_Sorted'}
OUTPUT_DIR_NAMES_LOWER = {x.lower() for x in OUTPUT_DIR_NAMES} | {'javsorted', '国产'}
# In-progress files written by qBittorrent / Aria2 / Gopeed / browsers.
DOWNLOAD_TEMP_SUFFIXES = ('.part', '.!qb', '.aria2', '.crdownload', '.tmp', '.gopeed', '.downloading')
SUBTITLE_EXTENSIONS = {'.srt', '.ass', '.ssa', '.vtt', '.sub', '.idx', '.sup', '.pgs', '.smi'}
DOWNLOAD_ROOT = '/downloads'


def _is_temp_download_name(name):
    return str(name or '').lower().endswith(DOWNLOAD_TEMP_SUFFIXES)


def _task_folder_for_source(source_path):
    """Validate a task *folder* under /downloads; never cross output boundaries.

    Only directories are accepted. A single file never widens to its parent
    (that parent may be a save/category directory shared by many tasks).
    """
    source = Path(_safe_download_path(source_path)).resolve()
    downloads = Path(DOWNLOAD_ROOT).resolve()
    try:
        rel = source.relative_to(downloads)
    except Exception:
        raise ValueError(f'路径不在下载目录内: {source_path}')
    if not rel.parts:
        raise ValueError('拒绝使用下载根目录作为任务目录')
    if rel.parts[0] in OUTPUT_DIR_NAMES or any(_is_temp_download_name(part) for part in rel.parts):
        raise ValueError(f'拒绝使用输出/未完成目录作为刮削源: {source_path}')
    if not source.is_dir():
        raise ValueError(f'任务路径不是文件夹，拒绝把上级目录当作任务目录: {source_path}')
    return source


def _validated_member(path):
    """Map one downloader member path into /downloads and reject output dirs."""
    mapped = Path(_safe_download_path(path))
    downloads = Path(DOWNLOAD_ROOT)
    try:
        rel = mapped.relative_to(downloads)
    except ValueError:
        raise ValueError(f'任务文件不在下载目录内: {path}')
    if not rel.parts or rel.parts[0] in OUTPUT_DIR_NAMES:
        raise ValueError(f'任务文件位于输出目录，拒绝: {path}')
    return mapped


def _gopeed_layout(detail):
    meta = detail.get('meta') if isinstance(detail.get('meta'), dict) else {}
    opts = meta.get('opts') if isinstance(meta.get('opts'), dict) else {}
    res = meta.get('res') if isinstance(meta.get('res'), dict) else {}
    base = str(opts.get('path') or DOWNLOAD_ROOT).rstrip('/')
    records = res.get('files') if isinstance(res.get('files'), list) else []
    # Gopeed: res.name is the torrent folder (multi-file); File.path is a
    # directory inside it and File.name the basename. opts.name renames the
    # folder (multi-file) or the file (single-file).
    resource_folder = str(res.get('name') or '')
    multi = len(records) > 1 or any((f or {}).get('path') for f in records)
    folder = str(opts.get('name') or resource_folder) if (multi and resource_folder) else ''
    selected = opts.get('selectFiles')
    selected_set = {str(x) for x in selected} if isinstance(selected, list) and selected else None
    members = []
    for index, f in enumerate(records):
        if not isinstance(f, dict):
            continue
        if selected_set is not None and str(index) not in selected_set:
            continue
        name = str(f.get('name') or '')
        if not multi and opts.get('name'):
            name = str(opts.get('name'))
        parts = [p for p in (folder, str(f.get('path') or ''), name) if p]
        if name:
            members.append(base + '/' + '/'.join(parts))
    if not members:
        members = _media_candidates_from_gopeed(detail)
    root = base + '/' + folder if folder else None
    return root, members


async def _task_layout_for_scrape(client, detail):
    """Exact files owned by one downloader task, plus its own root folder.

    ``root`` is None for single-file tasks or tasks without their own folder
    (e.g. qBittorrent "no subfolder" layout); cleanup then never removes
    directories, because the parent may be shared with other tasks.
    """
    root, members = None, []
    if client == 'qbittorrent':
        save = str(detail.get('save_path') or '').rstrip('/')
        root = detail.get('root_path') or None
        records = None
        task_hash = detail.get('hash')
        if task_hash and save:
            records = await qbittorrent_api('torrents/files', data={'hash': task_hash})
        if not isinstance(records, list) or not records:
            # Never fall back to walking the folder: it may hold other tasks'
            # files or unfinished data. No exact file list -> no scrape/cleanup.
            err = records.get('error') if isinstance(records, dict) else ''
            raise ValueError('qBittorrent 没有返回任务文件清单，已拒绝刮削和清理' + (f': {err}' if err else ''))
        for f in records:
            if not isinstance(f, dict):
                raise ValueError('qBittorrent 返回了无效文件清单')
            if f.get('priority', 1) == 0:
                continue
            name = str(f.get('name') or '').replace('\\', '/').lstrip('/')
            if not name or '..' in name.split('/'):
                raise ValueError('qBittorrent 返回了无效文件路径')
            try:
                progress = float(f.get('progress', 1))
            except (TypeError, ValueError):
                progress = 0.0
            if progress < 1:
                raise ValueError(f'任务尚未下载完成，拒绝刮削: {name} 进度 {progress * 100:.1f}%')
            members.append(save + '/' + name)
    elif client == 'aria2':
        bt = detail.get('bittorrent') if isinstance(detail.get('bittorrent'), dict) else {}
        info = bt.get('info') if isinstance(bt.get('info'), dict) else {}
        if bt.get('mode') == 'multi' and info.get('name') and detail.get('dir'):
            root = _join_task_path(detail.get('dir'), info.get('name'))
        for f in detail.get('files') or []:
            if str(f.get('selected', 'true')).lower() == 'false' or not f.get('path'):
                continue
            members.append(str(f['path']))
    elif client == 'gopeed':
        root, members = _gopeed_layout(detail)
    else:
        raise ValueError('不支持当前下载器')
    validated = [_validated_member(m) for m in members if m]
    if not validated:
        raise ValueError('没有从任务里识别到任务文件')
    if client == 'aria2':
        for member in validated:
            if os.path.lexists(str(member) + '.aria2'):
                raise ValueError(f'任务尚未下载完成，拒绝刮削: {member.name}.aria2 仍存在')
    root_path = None
    if root:
        root_path = Path(_safe_download_path(root))
        if root_path.exists():
            root_path = _task_folder_for_source(str(root_path))
        else:
            root_path = None
        if root_path is not None:
            for member in validated:
                if not _is_under(member, root_path):
                    raise ValueError(f'任务文件不在任务文件夹内，拒绝: {member}')
    return {'root': str(root_path) if root_path else None, 'members': [str(m) for m in validated]}


_PART_CODE_RE = re.compile(r'(?<![A-Z0-9])([A-Z]{2,8}-\d{2,5}|FC2-*PPV-*\d{5,8}|FC2-*\d{5,8})(?!\d)')
# What may follow the code (and an optional Chinese-subtitle marker) to mark a
# part: -CD1 / DISC2 / PART1 / PT2 / -1 / -A / A. Letters alone are ambiguous
# with "-C" (Chinese subtitles), so they only count as parts when a complete
# A, B[, C…] sequence exists (see _part_groups).
_PART_TAIL_RE = re.compile(
    r'^(?P<ch>(?:-CH|-C|CH)?[-. ]LTX(?:-CH|-C|CH)?|-CH|-C|CH)?(?:[-. ]?(?P<kind>CD|DISC|DISK|DVD|PART|PT)[-. ]?(?P<num>\d{1,2})'
    r'|-(?P<dnum>\d{1,2})|-?(?P<letter>[A-F]))(?![A-Z0-9])'
)
_BARE_PART_RE = re.compile(r'^(?:.*[-_. ])?(?P<kind>CD|DISC|DISK|DVD|PART|PT)[-_. ]?(?P<num>\d{1,2})$')
_PART_NOISE_RE = re.compile(r'(?:^|[^A-Z])(SAMPLE|TRAILER|PREVIEW)(?:[^A-Z]|$)')


def _video_part_info(path):
    """(group_key, family, index, base) when the file name carries a part marker."""
    import unicodedata
    stem = unicodedata.normalize('NFKC', Path(path).stem).upper().replace('_', '-')
    m = _PART_CODE_RE.search(stem)
    if m:
        tail = _PART_TAIL_RE.match(stem[m.end():])
        if not tail:
            return None
        code_key = re.sub(r'[^A-Z0-9]', '', m.group(1))
        edition = tail.group('ch') or ''
        base = stem[:m.end()] + edition
        if 'LTX' in edition:
            code_key += ':LTX' + (':C' if edition.strip('-. ') != 'LTX' else '')
        if tail.group('letter'):
            return (code_key, 'LETTER', ord(tail.group('letter')) - 64, base)
        if tail.group('dnum'):
            return (code_key, 'DASH', int(tail.group('dnum')), base)
        return (code_key, tail.group('kind').replace('DISK', 'DISC'), int(tail.group('num')), base)
    bare = _BARE_PART_RE.match(stem)
    if bare:
        return ('', bare.group('kind').replace('DISK', 'DISC'), int(bare.group('num')), '')
    return None


def _part_groups(videos):
    """Complete part sets: same code + same marker style, indices exactly 1..n, n >= 2."""
    groups = {}
    for video in videos:
        info = _video_part_info(video['path'])
        if info:
            key, family, index, base = info
            groups.setdefault((key, family), []).append((index, base, video))
    result = []
    for (key, family), items in groups.items():
        items.sort(key=lambda x: x[0])
        indices = [i for i, _, _ in items]
        if len(items) >= 2 and indices == list(range(1, len(items) + 1)):
            result.append({'family': family, 'base': items[0][1], 'videos': [v for _, _, v in items]})
    return result


def _human_size(n):
    return format_size(n)


def select_main_videos(layout, ratio=None, min_bytes=None):
    """Pick the video(s) to scrape from one task's exact member list.

    1. A complete part set (cd1/cd2…, part1/part2…, -1/-2…, A/B/C…) holding
       >= ``ratio`` of the task's bytes is scraped as a multi-part movie. Parts
       are checked first so a short last part is never left behind as "junk".
    2. Otherwise the single largest video must hold >= ``ratio`` of the bytes.
    3. Anything else (two versions, a season pack, mostly non-video…) is
       refused rather than guessed.
    """
    ratio = SCRAPE_MAIN_VIDEO_RATIO if ratio is None else ratio
    min_bytes = MIN_SCRAPE_VIDEO_BYTES if min_bytes is None else min_bytes
    total, videos = 0, []
    for member in layout.get('members') or []:
        item = Path(member)
        try:
            st = os.lstat(item)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if _is_temp_download_name(item.name):
            raise ValueError(f'任务内还有未完成的下载文件，已拒绝刮削: {item.name}')
        total += st.st_size
        if item.suffix.lower() in MEDIA_EXTENSIONS:
            videos.append({'path': str(item), 'size': st.st_size})
    if not videos or total <= 0:
        raise ValueError('任务内没有视频文件，已拒绝刮削和清理')
    for video in videos:
        video['ratio'] = round(video['size'] / total, 4)
    videos.sort(key=lambda v: v['size'], reverse=True)
    candidates = []
    for group in _part_groups(videos):
        size = sum(v['size'] for v in group['videos'])
        noisy = any(_PART_NOISE_RE.search(Path(v['path']).stem.upper()) for v in group['videos'])
        if not noisy and size >= ratio * total and size >= min_bytes:
            candidates.append((size, group))
    if candidates:
        size, group = max(candidates, key=lambda x: x[0])
        return {'mode': 'multi_part', 'videos': group['videos'], 'base': group['base'], 'family': group['family'],
                'total_bytes': total, 'selected_bytes': size, 'ratio': round(size / total, 4)}
    main = videos[0]
    if main['size'] >= ratio * total and main['size'] >= min_bytes:
        return {'mode': 'single', 'videos': [main], 'base': '', 'family': '',
                'total_bytes': total, 'selected_bytes': main['size'], 'ratio': main['ratio']}
    listing = '；'.join(f"{Path(v['path']).name} {_human_size(v['size'])} ({v['ratio'] * 100:.0f}%)" for v in videos[:5])
    if main['size'] < min_bytes:
        reason = f'最大的视频也小于 {_human_size(min_bytes)}'
    else:
        reason = f'没有单个视频或完整分段（cd1/cd2、A/B/C…）占到任务总大小的 {ratio * 100:.0f}%'
    raise ValueError(f'{reason}，无法确定主视频，已拒绝刮削和清理。视频: {listing}')


def _large_video_members(layout):
    """Compatibility wrapper: the selected main video(s), largest first."""
    try:
        return select_main_videos(layout)['videos']
    except ValueError:
        return []


def _large_video_files_in_folder(folder):
    root = Path(folder).resolve()
    if not root.exists() or not root.is_dir():
        raise ValueError(f'下载任务源文件夹不存在: {root}')
    members = [str(p) for p in root.rglob('*') if not any(part in OUTPUT_DIR_NAMES for part in p.parts)]
    return _large_video_members({'members': members})


def _cleanup_task_members(layout, keep_min_bytes=MIN_SCRAPE_VIDEO_BYTES):
    """After a verified scrape, delete only this task's own leftover files.

    Never deletes files that are not members of the task, symlinks, in-progress
    download files, subtitles, or anything >= ``keep_min_bytes`` (callers pass
    the bytes that were *not* selected, so nothing that could be real content
    is removed). Directories are removed only when empty and strictly inside
    the task's own root folder.
    """
    root = layout.get('root')
    result = {'task_folder': root, 'small_files_deleted': [], 'empty_dirs_deleted': [], 'task_folder_deleted': False, 'remaining': [], 'kept': []}
    for member in layout.get('members') or []:
        item = Path(member)
        try:
            st = os.lstat(item)
        except FileNotFoundError:
            continue
        except OSError as exc:
            result.setdefault('errors', []).append({'path': member, 'error': str(exc)})
            continue
        try:
            if not stat.S_ISREG(st.st_mode) or _is_temp_download_name(item.name) or item.suffix.lower() in SUBTITLE_EXTENSIONS or st.st_size >= keep_min_bytes:
                result['kept'].append(member)
                continue
            item.unlink()
            result['small_files_deleted'].append({'path': member, 'size': st.st_size})
        except Exception as exc:
            result.setdefault('errors', []).append({'path': member, 'error': str(exc)})
    if not root:
        result['reason'] = 'task_has_no_own_folder'
        return result
    root_path = Path(root)
    if not root_path.exists():
        result['task_folder_deleted'] = True
        result['reason'] = 'already_missing'
        return result
    for dirpath, dirnames, filenames in os.walk(root_path, topdown=False, followlinks=False):
        current = Path(dirpath)
        if current == root_path or current.is_symlink() or not _is_under(current, root_path):
            continue
        try:
            current.rmdir()
            result['empty_dirs_deleted'].append(str(current))
        except OSError:
            pass
    try:
        root_path.rmdir()
        result['task_folder_deleted'] = True
    except OSError:
        try:
            result['remaining'] = [str(x) for x in root_path.iterdir()]
        except Exception:
            result['remaining'] = ['<unable to list>']
    return result


def _cleanup_small_files_and_empty_dirs(task_folder, keep_min_bytes=MIN_SCRAPE_VIDEO_BYTES):
    """Compatibility wrapper: clean a folder that is itself a task root."""
    root = _task_folder_for_source(task_folder)
    members = [str(p) for p in root.rglob('*') if not p.is_dir()]
    return _cleanup_task_members({'root': str(root), 'members': members}, keep_min_bytes)


def _extract_code_from_path(path):
    m = CODE_RE.search(str(path or '').upper())
    return m.group(0) if m else ''


def _scrape_output_contains_code(output_path, code):
    if not code:
        return True
    root = Path(output_path).resolve()
    if not root.exists():
        return False
    code_upper = code.upper()
    try:
        for child in root.rglob('*'):
            if code_upper in child.name.upper():
                return True
    except Exception:
        return False
    return False


def _safe_download_path(path, *, allow_sorted=False):
    path = str(path or '').replace('\\', '/').strip()
    if not path:
        return ''
    path = re.sub(r'/{2,}', '/', path)
    # qBittorrent reports host/container paths like /video while JavMaster mounts the same root as /downloads.
    if path.startswith('/video/') or path == '/video':
        path = '/downloads' + path[len('/video'):]
    if path.startswith('/app/Downloads/video/') or path == '/app/Downloads/video':
        path = '/downloads' + path[len('/app/Downloads/video'):]
    if path.startswith('/data/') or path == '/data':
        path = '/downloads' + path[len('/data'):]
    if not (path == '/downloads' or path.startswith('/downloads/')):
        raise ValueError(f'只允许刮削下载挂载目录内的文件，当前路径: {path}')
    # No '.'/'..' segments or other non-canonical forms: a string prefix check
    # alone lets '/downloads/../app/data' escape the download root.
    if '\x00' in path or any(seg in ('.', '..') for seg in path.split('/')):
        raise ValueError(f'路径包含 . 或 .. 段，已拒绝: {path}')
    if posixpath.normpath(path) != (path.rstrip('/') or '/'):
        raise ValueError(f'路径不是规范形式，已拒绝: {path}')
    blocked = ['/.part']
    if not allow_sorted:
        blocked += ['/JAV_Sorted/', '/MDC_Failed/', '/toBeSorted/', '/Chinese_Sorted/']
    normalized = path.rstrip('/') + ('/' if not path.endswith('/') else '')
    if any(x in normalized for x in blocked):
        raise ValueError('该路径属于未完成或已整理目录，已拒绝刮削')
    return path


def _join_task_path(base, name):
    base = str(base or '').replace('\\', '/').rstrip('/')
    name = str(name or '').replace('\\', '/').lstrip('/')
    return f"{base}/{name}" if base and name else base or name


def _media_candidates_from_gopeed(detail):
    meta = detail.get('meta') if isinstance(detail, dict) else {}
    opts = meta.get('opts') if isinstance(meta, dict) else {}
    res = meta.get('res') if isinstance(meta, dict) else {}
    base = opts.get('path') or '/downloads'
    candidates = []
    files = res.get('files') if isinstance(res, dict) else []
    selected = opts.get('selectFiles') if isinstance(opts, dict) else None
    selected_set = {str(x) for x in selected} if isinstance(selected, list) else None
    if isinstance(files, list):
        for i, f in enumerate(files):
            if selected_set is not None and str(i) not in selected_set and str(f.get('index', '')) not in selected_set:
                continue
            name = f.get('path') or f.get('name') if isinstance(f, dict) else ''
            if name and Path(str(name)).suffix.lower() in MEDIA_EXTENSIONS:
                candidates.append(_join_task_path(base, name))
    name = detail.get('name') or res.get('name') if isinstance(res, dict) else detail.get('name')
    if not candidates and name:
        candidates.append(_join_task_path(base, name))
    return candidates


QB_INCOMPLETE_STATES = frozenset({
    'checkingUP', 'checkingDL', 'checkingResumeData', 'moving', 'metaDL', 'forcedMetaDL',
    'allocating', 'error', 'missingFiles', 'downloading', 'stalledDL', 'queuedDL', 'forcedDL',
})


def _ensure_task_complete(client, detail):
    """Refuse running/paused/checking tasks before any file is touched."""
    detail = detail if isinstance(detail, dict) else {}
    if client == 'gopeed':
        status = str(detail.get('status') or '')
        if status != 'done':
            raise ValueError(f'任务尚未下载完成，拒绝刮削: 状态 {status or "未知"}')
        return
    if client == 'qbittorrent':
        try:
            progress = float(detail.get('progress'))
        except (TypeError, ValueError):
            progress = 0.0
        try:
            amount_left = int(detail.get('amount_left'))
        except (TypeError, ValueError):
            amount_left = -1
        state = str(detail.get('state') or '')
        if progress < 1 or amount_left != 0 or state in QB_INCOMPLETE_STATES:
            raise ValueError(f'任务尚未下载完成，拒绝刮削: 状态 {state or "未知"}，进度 {progress * 100:.1f}%，剩余 {amount_left}')
        return
    if client == 'aria2':
        status = str(detail.get('status') or '')
        if status != 'complete':
            raise ValueError(f'任务尚未下载完成，拒绝刮削: 状态 {status or "未知"}')
        return
    raise ValueError('不支持当前下载器')


async def _task_detail_for_scrape(task_id, require_complete=True):
    client = await selected_download_client()
    if not str(task_id or '').strip():
        raise ValueError('missing task id')
    task_id = validate_task_id(client, task_id)
    detail = None
    if client == 'gopeed':
        res = await gopeed_api(f"tasks/{quote(task_id, safe='')}")
        data = res.get('data') if isinstance(res, dict) else None
        if isinstance(data, dict) and data:
            detail = data
    elif client == 'qbittorrent':
        rows = await qbittorrent_api('torrents/info', data={'hashes': task_id})
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and str(row.get('hash') or '').lower() == task_id.lower():
                    detail = row
                    break
    elif client == 'aria2':
        res = await aria2_rpc('aria2.tellStatus', [task_id, ARIA2_TASK_KEYS])
        if isinstance(res, dict) and not res.get('error'):
            detail = res
    if detail is None:
        raise ValueError('找不到任务或不支持当前下载器')
    if require_complete:
        _ensure_task_complete(client, detail)
    return client, detail


def _verify_scrape_result(scraper_result, source_path, output_path, source_paths=None):
    """The scraper must have produced the final video(s) (+NFO) and moved the source(s)."""
    result = scraper_result if isinstance(scraper_result, dict) else {}
    out_root = Path(output_path).resolve()
    video_path = result.get('video_path')
    sources = list(source_paths or [source_path])
    if len(sources) > 1 and len(result.get('video_paths') or []) != len(sources):
        raise ValueError('刮削器没有返回全部分段的目标文件，已跳过清理')
    if video_path:
        for target in (result.get('video_paths') or [video_path]):
            video = Path(target)
            if not video.is_file() or not _is_under(video, out_root):
                raise ValueError(f'刮削器报告成功但目标视频不存在: {target}；源文件已保留')
        nfo_path = result.get('nfo_path')
        if nfo_path and not Path(nfo_path).is_file():
            raise ValueError(f'刮削器报告成功但 NFO 不存在: {nfo_path}；源文件已保留')
    else:
        code = _extract_code_from_path(source_path) or str(result.get('code') or '')
        if not _scrape_output_contains_code(output_path, code):
            raise ValueError(f'刮削器报告成功但没有在输出目录找到包含 {code or "源番号"} 的文件；源文件已保留')
    for src in sources:
        if Path(src).exists():
            raise ValueError(f'刮削后源视频仍在下载目录，已跳过清理: {src}')


async def scrape_completed_task(task_id, output_path=None):
    settings = await get_settings()
    output_path = _safe_download_path(output_path or settings.get('scrape_output_path') or '/downloads/JAV_Sorted', allow_sorted=True)
    client, detail = await _task_detail_for_scrape(task_id)
    classification = classify_task_media(detail, client)
    if not classification['jav_scrape_eligible']:
        raise ValueError('仅允许刮削已识别的 JAV 任务；普通影视或未知类型已拒绝：' + classification['media_type_reason'])
    layout = await _task_layout_for_scrape(client, detail)
    selection = await asyncio.to_thread(select_main_videos, layout)
    large_videos = selection['videos']
    source_path = large_videos[0]['path']
    source_paths = [v['path'] for v in large_videos]
    scrape_options = {'members': layout['members']}
    if settings.get('title_translation_target'):
        scrape_options['title_translation_target'] = settings['title_translation_target']
        provider = settings['title_translation_provider']
        scrape_options['title_translation_provider'] = provider
        if provider in title_providers.KEY_FIELDS:
            raw = await load_json(SETTINGS_FILE, {})
            scrape_options['translation_key'] = raw.get(title_providers.KEY_FIELDS[provider], '') if isinstance(raw, dict) else ''
            if provider == 'azure':
                scrape_options['translation_region'] = settings['azure_translate_region']
    if selection['mode'] == 'multi_part':
        scrape_options.update(parts=source_paths, code_source=selection['base'] or None)
    scraper_result = await scrape_single_movie(source_path, output_path, **scrape_options)
    await asyncio.to_thread(_verify_scrape_result, scraper_result, source_path, output_path, source_paths)
    # Everything not selected is at most (1 - ratio) of the task; never delete
    # a leftover larger than that share.
    keep_min = max(1, selection['total_bytes'] - selection['selected_bytes'] + 1)
    cleanup = await asyncio.to_thread(_cleanup_task_members, layout, keep_min)
    task_list_removal = None
    if settings.get('scrape_remove_task_after_success'):
        task_list_removal = await delete_task(task_id, False)
    return {
        'task_folder': layout.get('root'),
        'source_path': source_path,
        'large_videos': large_videos,
        'selection': {k: v for k, v in selection.items() if k != 'videos'},
        'output_path': output_path,
        'scraper': scraper_result,
        'cleanup': cleanup,
        'task_list_removal': task_list_removal,
    }


async def get_code_watchlist():
    data = await load_json(WATCHLIST_FILE, [])
    return [str(x).upper() for x in data] if isinstance(data, list) else []


async def add_codes(raw):
    if isinstance(raw, str):
        raw = raw.replace("，", " ").replace(",", " ").split()
    added, existed, errors = [], [], []
    wanted = [str(x).upper().strip() for x in raw if str(x).strip()]

    def _apply(data):
        watchlist = [str(x).upper() for x in data] if isinstance(data, list) else []
        added.clear(); existed.clear(); errors.clear()
        for code in wanted:
            if not CODE_RE.fullmatch(code):
                errors.append(f"番号格式不正确：{code}")
            elif code in watchlist:
                existed.append(code)
            else:
                watchlist.append(code); added.append(code)
        return watchlist

    watchlist = await update_json(WATCHLIST_FILE, [], _apply)
    return {"added": added, "existed": existed, "errors": errors, "watchlist": watchlist}


async def remove_code(code):
    code = str(code).upper().strip()
    removed = []

    def _apply(data):
        watchlist = [str(x).upper() for x in data] if isinstance(data, list) else []
        kept = [x for x in watchlist if x != code]
        removed.append(len(kept) != len(watchlist))
        return kept

    watchlist = await update_json(WATCHLIST_FILE, [], _apply)
    return {"removed": bool(removed and removed[-1]), "watchlist": watchlist}


def filter_resources(resources, min_gb=None, max_gb=None, keyword=""):
    kw = (keyword or "").lower().strip()
    out = []
    for r in resources:
        size_gb = (r.get("size_bytes") or 0) / 1024**3
        if min_gb not in (None, "") and size_gb < float(min_gb):
            continue
        if max_gb not in (None, "") and size_gb > float(max_gb):
            continue
        if kw and kw not in (r.get("title", "").lower()):
            continue
        out.append(r)
    return out


async def search_sukebei(code, limit=50, min_gb=None, max_gb=None, keyword=""):
    code = str(code).upper().strip()
    url = f"https://sukebei.nyaa.si/?page=rss&q={quote(code)}&c=0_0&f=0"
    items = []
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=20) as resp:
            text = await resp.text()
    root = ET.fromstring(text)
    for idx, item in enumerate(root.findall("./channel/item")):
        title = item.findtext("title") or ""
        link = item.findtext("link") or ""
        pub_date = item.findtext("pubDate") or ""
        size_text = item.findtext(f"{NYAA_NS}size") or ""
        seeders = int(item.findtext(f"{NYAA_NS}seeders") or 0)
        leechers = int(item.findtext(f"{NYAA_NS}leechers") or 0)
        downloads = int(item.findtext(f"{NYAA_NS}downloads") or 0)
        infohash = normalize_infohash(item.findtext(f"{NYAA_NS}infoHash") or "")
        size_bytes = parse_size_to_bytes(size_text)
        items.append({"id": f"{code}-{idx}", "code": code, "title": title, "link": link, "infohash": infohash, "pubDate": pub_date, "size": size_text, "size_bytes": size_bytes, "size_text": format_size(size_bytes), "seeders": seeders, "leechers": leechers, "downloads": downloads})
    items.sort(key=lambda x: (x["seeders"], x["size_bytes"]), reverse=True)
    return filter_resources(items[: int(limit or 50)], min_gb, max_gb, keyword)


def task_matches_code(task, code):
    code = str(code or "").upper().strip()
    if not code:
        return False
    compact = re.sub(r"[^A-Z0-9]", "", code)
    haystacks = []

    def collect(obj):
        if isinstance(obj, dict):
            for key in ("name", "title", "url", "uri", "link"):
                val = obj.get(key)
                if isinstance(val, str):
                    haystacks.append(val)
            for key in ("req", "meta", "res", "files"):
                collect(obj.get(key))
        elif isinstance(obj, list):
            for item in obj:
                collect(item)

    collect(task)
    for value in haystacks:
        upper = value.upper()
        if code in upper or (compact and compact in re.sub(r"[^A-Z0-9]", "", upper)):
            return True
    return False


async def find_download_task_by_code(code):
    seen = set()
    tasks = []
    for status in ("running", "done"):
        for task in await list_tasks(status):
            if not isinstance(task, dict):
                continue
            task_id = task.get("id") or task.get("hash") or task.get("gid") or id(task)
            if task_id in seen:
                continue
            seen.add(task_id)
            tasks.append(task)
    for task in tasks:
        if task_matches_code(task, code):
            return task
    return None


def _download_task_label(task):
    if not isinstance(task, dict):
        return ""
    return str(task.get("name") or task.get("title") or aria2_task_name(task) or task.get("id") or task.get("hash") or task.get("gid") or "")


async def download_codes_presence(codes):
    """Return download presence for codes across current downloader running/done lists.

    Shape mirrors jellyfin_codes_presence enough for the actress UI: per code booleans
    plus task label/status for tooltips/debugging. Running wins over done so an active
    re-download is visible even if an older completed task remains in the done list.
    """
    wanted = []
    for code in codes or []:
        c = str(code or "").upper().strip()
        if c and c not in wanted:
            wanted.append(c)
    result = {c: {"downloading": False, "download_done": False, "download_status": "", "download_task_name": ""} for c in wanted}
    if not wanted:
        return result
    for status in ("running", "done"):
        try:
            tasks = await list_tasks(status)
        except Exception:
            tasks = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            task_status = str(task.get("status") or task.get("state") or status)
            task_name = _download_task_label(task)
            for code in wanted:
                if task_matches_code(task, code):
                    if status == "running":
                        result[code].update({"downloading": True, "download_status": task_status, "download_task_name": task_name})
                    elif not result[code].get("downloading"):
                        result[code].update({"download_done": True, "download_status": task_status, "download_task_name": task_name})
    return result


async def wait_for_download_task(code, timeout=30, interval=2):
    deadline = time.time() + max(1, float(timeout or 30))
    while True:
        task = await find_download_task_by_code(code)
        if task:
            return task
        if time.time() >= deadline:
            return None
        await asyncio.sleep(interval)


class InvalidPushLink(ValueError):
    """A push request whose link/infohash is not on the whitelist."""


_PUSH_INFOHASH_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})$")
_PUSH_TORRENT_RE = re.compile(r"^https://sukebei\.nyaa\.si/download/\d+\.torrent$")
_PUSH_LINK_MAX_LEN = 8192


def validate_push_link(link, infohash=None):
    """Whitelist for links handed to a downloader.

    Accepted: magnet links carrying ``xt=urn:btih:<40 hex | 32 base32>`` and
    ``https://sukebei.nyaa.si/download/<digits>.torrent``. An infohash, when
    given, must be 40 hex or 32 base32 characters. Raises InvalidPushLink
    (a ValueError) otherwise; returns the stripped link.
    """
    if not isinstance(link, str):
        raise InvalidPushLink("推送链接无效：只允许 magnet 链接或 sukebei.nyaa.si 种子链接")
    link = link.strip()
    if not link or len(link) > _PUSH_LINK_MAX_LEN or re.search(r"[\x00-\x1f\x7f]", link):
        raise InvalidPushLink("推送链接无效：只允许 magnet 链接或 sukebei.nyaa.si 种子链接")
    if infohash not in (None, "") and not _PUSH_INFOHASH_RE.fullmatch(str(infohash).strip()):
        raise InvalidPushLink("infohash 无效：必须是 40 位十六进制或 32 位 base32")
    if _PUSH_TORRENT_RE.fullmatch(link):
        return link
    if link[:8].lower() == "magnet:?":
        params = parse_qs(link[8:], keep_blank_values=True)
        for xt in params.get("xt", []):
            m = re.fullmatch(r"urn:btih:([0-9A-Za-z]+)", xt.strip(), re.I)
            if m and _PUSH_INFOHASH_RE.fullmatch(m.group(1)):
                return link
        raise InvalidPushLink("magnet 链接无效：缺少有效的 xt=urn:btih:<40 位十六进制或 32 位 base32>")
    raise InvalidPushLink("推送链接无效：只允许 magnet 链接或 https://sukebei.nyaa.si/download/<id>.torrent")


async def push_resource_to_downloader(link, code=None, download_client=None, infohash=None):
    # Reject anything off the whitelist before talking to a downloader.
    link = validate_push_link(link, infohash)
    client = await selected_download_client(download_client)
    result = {"client": client, "pushed": None, "task_found": False, "task": None, "removed_code": False}
    created_id = None
    if client == "gopeed":
        conn = await gopeed_connection_settings(False)
        payload = {"req": {"url": link}, "opt": {}}
        if conn.get("download_path"):
            payload["opt"]["path"] = conn["download_path"]
        # Gopeed keeps arbitrary labels on the task; used as a second marker.
        payload["req"]["labels"] = {"creator": JAVMASTER_TASK_TAG}
        result["pushed"] = await gopeed_api("tasks", method="POST", data=payload)
        if isinstance(result["pushed"], dict) and isinstance(result["pushed"].get("data"), str):
            created_id = result["pushed"]["data"]
    elif client == "qbittorrent":
        conn = await qbittorrent_connection_settings(False)
        data = {"urls": link, "tags": JAVMASTER_TASK_TAG}
        if conn.get("download_path"):
            data["savepath"] = conn["download_path"]
        result["pushed"] = await qbittorrent_api("torrents/add", method="POST", data=data)
        # qBittorrent answers HTTP 200 "Fails." when it rejects the torrent.
        if isinstance(result["pushed"], dict) and str(result["pushed"].get("text") or "").strip().lower().startswith("fail"):
            result["pushed"] = {"error": "qBittorrent 拒绝了该种子（可能已存在或链接无效）"}
    elif client == "aria2":
        conn = await aria2_connection_settings(False)
        opts = {}
        if conn.get("download_path"):
            opts["dir"] = conn["download_path"]
        result["pushed"] = await aria2_rpc("aria2.addUri", [[link], opts])
        if isinstance(result["pushed"], str):
            created_id = result["pushed"]
    else:
        result["pushed"] = {"error": "unsupported client"}
    pushed_ok = not (isinstance(result["pushed"], dict) and result["pushed"].get("error"))
    if pushed_ok:
        try:
            await record_javmaster_task(client, task_id=created_id, infohash=infohash, link=link, code=code)
        except Exception as exc:  # registry is best effort; never fail the push
            print(f"⚠️ record_javmaster_task failed: {exc}")
    if code:
        task = await wait_for_download_task(code)
        result["task_found"] = bool(task)
        if task:
            meta = task.get("meta") if isinstance(task.get("meta"), dict) else {}
            result["task"] = {"id": task.get("id") or task.get("hash") or task.get("gid"), "name": task.get("name") or meta.get("name") or aria2_task_name(task)}
            try:
                await record_javmaster_task(client, task=task, code=code)
            except Exception as exc:
                print(f"⚠️ record_javmaster_task failed: {exc}")
            settings = await get_settings()
            if settings.get("auto_remove_code_after_push"):
                removed = await remove_code(code)
                result["removed_code"] = bool(removed.get("removed"))
    return result


# Backward-compatible name used by existing bot/web code.
async def push_resource_to_gopeed(link, code=None, infohash=None):
    return await push_resource_to_downloader(link, code, infohash=infohash)


async def get_resource_state():
    data = await load_json(RESOURCE_STATE_FILE, {"codes": {}, "updates": [], "last_auto_run": None, "actress_updates": [], "scheduler": {}})
    if not isinstance(data, dict):
        data = {"codes": {}, "updates": [], "last_auto_run": None, "actress_updates": [], "scheduler": {}}
    data.setdefault("codes", {})
    data.setdefault("updates", [])
    data.setdefault("actress_updates", [])
    data.setdefault("last_auto_run", None)
    data.setdefault("scheduler", {})
    return data


async def mark_home_updates_seen():
    counts = {}

    def _apply(state):
        if not isinstance(state, dict):
            state = {}
        counts["code"] = len(state.get("updates") or [])
        counts["actress"] = len(state.get("actress_updates") or [])
        if counts["code"] or counts["actress"]:
            state["updates"] = []
            state["actress_updates"] = []
            state["updates_seen_at"] = int(time.time())
        return state

    await update_json(RESOURCE_STATE_FILE, {}, _apply)
    code_updates, actress_updates = counts.get("code", 0), counts.get("actress", 0)
    return {"cleared": code_updates + actress_updates, "code_updates": code_updates, "actress_updates": actress_updates}


def _normalize_actress_seen_name(value):
    return re.sub(r"\s+", "", str(value or "")).lower()


def _same_actress_name(a, b):
    return _normalize_actress_seen_name(a) == _normalize_actress_seen_name(b)


async def mark_actress_updates_seen(name: str | None = None):
    """Clear actress update badges.

    When ``name`` is provided, only clear that actress; this keeps other
    actresses' unread update prompts visible after opening one actress detail
    page. Omitting ``name`` preserves the legacy bulk-clear behavior for any
    old clients that still call the endpoint without a payload.
    """
    now = int(time.time())
    counts = {"items": 0, "updates": 0}

    def _apply_items(data):
        items = data if isinstance(data, list) else []
        counts["items"] = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            if name and not _same_actress_name(item.get("name"), name):
                continue
            if item.get("has_new_work"):
                counts["items"] += 1
            for key in ("has_new_work", "new_work_title", "new_work_date", "new_work_ts"):
                item.pop(key, None)
        return items

    await update_json(ACTRESS_WATCHLIST_FILE, [], _apply_items)

    def _apply_state(state):
        if not isinstance(state, dict):
            state = {}
        updates = state.get("actress_updates") or []
        if name:
            remaining = [u for u in updates if not _same_actress_name(u.get("name") if isinstance(u, dict) else None, name)]
        else:
            remaining = []
        counts["updates"] = len(updates) - len(remaining)
        if counts["updates"]:
            state["actress_updates"] = remaining
            state["actress_updates_seen_at"] = now
        return state

    await update_json(RESOURCE_STATE_FILE, {}, _apply_state)
    cleared_items, actress_updates = counts["items"], counts["updates"]
    return {"cleared": cleared_items + actress_updates, "actresses": cleared_items, "actress_updates": actress_updates, "name": name}


SYDNEY_TZ = ZoneInfo("Australia/Sydney")


def scheduler_now():
    return datetime.now(SYDNEY_TZ)


def scheduler_due(settings, state, prefix):
    """Return True when a configured scheduler prefix is due.

    Shared by the Web GUI background loop and schedulers.py (independent of
    the Discord bot) so the settings page is the single source of truth.
    """
    if not settings.get(f"{prefix}_enabled"):
        return False
    mode = str(settings.get(f"{prefix}_schedule_mode") or "interval")
    last = (state.get("scheduler") or {}).get(prefix) or {}
    now = scheduler_now()
    now_ts = int(now.timestamp())
    if mode == "daily":
        target = str(settings.get(f"{prefix}_daily_time") or "09:00")[:5]
        today = now.strftime("%Y-%m-%d")
        return last.get("last_date") != today and now.strftime("%H:%M") >= target
    try:
        hours = float(settings.get(f"{prefix}_interval_hours") or 6)
    except Exception:
        hours = 6
    return not last.get("last_run") or now_ts - int(last.get("last_run") or 0) >= max(1, hours) * 3600


async def refresh_code_resources(code=None):
    codes = [code.upper()] if code else await get_code_watchlist()
    results = {}
    for c in codes:
        try:
            results[c] = ("ok", await search_sukebei(c, limit=50))
        except Exception as exc:
            results[c] = ("error", str(exc))

    # Merge into the *current* state: searches take minutes and other writers
    # (seen markers, actress refresh, notifications) must not be overwritten.
    def _apply(state):
        if not isinstance(state, dict):
            state = {}
        codes_state = state.setdefault("codes", {})
        updates = []
        for c, (kind, payload) in results.items():
            if kind == "error":
                codes_state.setdefault(c, {})["error"] = payload
                continue
            resources = payload
            old_links = set((codes_state.get(c) or {}).get("links", []))
            new_links = [r["link"] for r in resources if r.get("link")]
            diff = [r for r in resources if r.get("link") not in old_links]
            if old_links and diff:
                updates.append({"code": c, "count": len(diff), "latest": diff[0], "ts": int(time.time())})
            codes_state[c] = {"count": len(resources), "links": new_links, "last_checked": int(time.time()), "has_resources": bool(resources), "latest_title": resources[0]["title"] if resources else ""}
        if updates:
            state["updates"] = (updates + (state.get("updates") or []))[:50]
        state["last_auto_run"] = int(time.time())
        return state

    await update_json(RESOURCE_STATE_FILE, {}, _apply)
    return await get_resource_state()


async def watchlist_with_resource_state():
    codes = await get_code_watchlist()
    state = await get_resource_state()
    return [{"code": c, **state.get("codes", {}).get(c, {})} for c in codes]


def _normalize_actress_items(data):
    """str -> dict, setdefault aliases/latest_seen; drops malformed entries."""
    normalized = []
    if not isinstance(data, list):
        return normalized
    for item in data:
        if isinstance(item, str):
            normalized.append({"name": item, "aliases": [item], "latest_seen": None})
        elif isinstance(item, dict) and item.get("name"):
            item.setdefault("aliases", [item["name"]]); item.setdefault("latest_seen", None); normalized.append(item)
    return normalized


async def get_actress_watchlist():
    data = await load_json(ACTRESS_WATCHLIST_FILE, [])
    return _normalize_actress_items(data)


async def mutate_actress_watchlist(fn):
    """Read-modify-write the actress watchlist under the shared JSON lock.

    ``fn(items)`` is a SYNC function that mutates the freshly loaded,
    normalised list in place; its return value is returned. Use this instead
    of get_actress_watchlist() + save_actress_watchlist() so a slow caller can
    never overwrite changes made in between.
    """
    box = {}

    def _apply(data):
        items = _normalize_actress_items(data)
        box["result"] = fn(items)
        return items

    await update_json(ACTRESS_WATCHLIST_FILE, [], _apply)
    return box.get("result")


async def save_actress_watchlist(items):
    """Compatibility: whole-list save. Prefer mutate_actress_watchlist()."""
    await save_json(ACTRESS_WATCHLIST_FILE, items)


# Labels that only publish compilations / "best of" releases.
COMPILATION_CODE_PREFIXES = frozenset({"OFJE", "MIZD", "PBD", "BMW", "MKMP", "IDBD"})
_COMPILATION_TITLE_RE = re.compile(r"(総集|全作品|BEST|ベスト|コンプリート|合集|総集編|\d+時間|\d+H|永久保存版|女優\d+人|\d{2,}人|\d{2,}名|\d{2,}発)", re.I)
# Re-editions of an existing release (Blu-ray / remaster) are not new works.
_REEDITION_TITLE_RE = re.compile(r"(ブルーレイ|Blu-?ray|BD版|リマスター|remaster)", re.I)


def is_compilation_work(work):
    if not isinstance(work, dict):
        return False
    if work.get("is_compilation"):
        return True
    prefix = re.sub(r"[^A-Z]", "", str(work.get("code") or "").upper().split("-")[0])
    title = str(work.get("title") or "")
    return prefix in COMPILATION_CODE_PREFIXES or bool(_COMPILATION_TITLE_RE.search(title) or _REEDITION_TITLE_RE.search(title))


def latest_original_work(works):
    """Newest work that is not a compilation/omnibus (falls back to the newest)."""
    works = [w for w in (works or []) if isinstance(w, dict) and w.get("code")]
    for work in works:
        if not is_compilation_work(work):
            return work
    return works[0] if works else None


async def refresh_actress_works(delay_seconds=3):
    """Refresh watched actresses sequentially, with a small delay between sites requests.

    The delay reduces the chance of triggering upstream anti-bot throttling.
    Each item is saved after it is checked so the UI can show per-actress
    refresh/highlight state even while a long refresh is in progress.
    """
    from bot import fetch_actress_works
    items = await get_actress_watchlist()
    updates = []
    total = len(items)
    try:
        delay_seconds = max(0, float(delay_seconds or 0))
    except Exception:
        delay_seconds = 3
    for idx, item in enumerate(items):
        now = int(time.time())
        item["refresh_order"] = idx + 1
        item["last_refresh_started"] = now
        rename_to = None
        try:
            fetched = await fetch_actress_works(item.get("name", ""), limit=50, known_codes=[w.get("code") for w in (item.get("last_works") or []) if isinstance(w, dict)][:8])
            canonical, works, matched_query, warning = fetched
            # JavLibrary is the authoritative actress-name database: follow
            # its star name when it differs from the watchlist name.
            star = str(getattr(fetched, "javlibrary_star", None) or "").strip()
            if star and not warning and not _same_actress_name(star, item.get("name")):
                rename_to = star
            if warning or not works:
                item["last_checked"] = int(time.time())
                item["last_error"] = warning or "No works"
            else:
                # Compilations / "best of" omnibus releases are not new works.
                newest = latest_original_work(works) or {}
                latest = newest.get("code")
                old_latest = item.get("latest_seen")
                old_date = next((w.get("date") for w in works if w.get("code") == old_latest), "") or ""
                item["last_checked"] = int(time.time())
                item["last_works"] = works[:50]
                item.pop("last_error", None)
                if latest and latest != old_latest:
                    # A source change can reorder same-period works; only a work
                    # dated on/after the previously seen one counts as new.
                    is_newer = not old_date or (newest.get("date") or "") >= old_date
                    if is_newer:
                        item["latest_seen"] = latest
                    if old_latest and is_newer:
                        item["has_new_work"] = True
                        item["new_work_ts"] = int(time.time())
                        item["new_work_title"] = newest.get("title") or ""
                        item["new_work_date"] = newest.get("date") or ""
                        updates.append({"name": item.get("name"), "old": old_latest, "latest": latest, "work": newest, "ts": int(time.time())})
        except Exception as exc:
            item["last_checked"] = int(time.time())
            item["last_error"] = str(exc)
        # Persist after every actress so the page can reflect refresh order and
        # highlights. Merge this one actress into the *current* file so actresses
        # added/removed/marked seen during a long refresh are not overwritten.
        include_new_work = bool(updates and updates[-1].get("name") == item.get("name") and updates[-1].get("_saved") is not True)
        old_name = item.get("name")
        renamed = None
        if rename_to:
            renamed = await _merge_actress_item(item, include_new_work=include_new_work, rename_to=rename_to)
        else:
            await _merge_actress_item(item, include_new_work=include_new_work)
        new_updates = [u for u in updates if u.get("_saved") is not True]
        for u in new_updates:
            u["_saved"] = True
        if renamed:
            item["name"] = renamed
            for u in updates:
                if u.get("name") == old_name:
                    u["name"] = renamed

        def _apply_state(state, new_updates=new_updates, old_name=old_name, renamed=renamed):
            if not isinstance(state, dict):
                state = {}
            if renamed:
                # Existing update badges must follow the renamed watchlist item.
                for u in state.get("actress_updates") or []:
                    if isinstance(u, dict) and _same_actress_name(u.get("name"), old_name):
                        u["name"] = renamed
            if new_updates:
                clean = [{k: v for k, v in u.items() if k != "_saved"} for u in new_updates]
                state["actress_updates"] = (clean + (state.get("actress_updates") or []))[:50]
            state["last_actress_auto_run"] = int(time.time())
            return state

        await update_json(RESOURCE_STATE_FILE, {}, _apply_state)
        if idx < total - 1 and delay_seconds:
            await asyncio.sleep(delay_seconds)
    for u in updates:
        u.pop("_saved", None)
    return {"checked": len(items), "updates": updates, "watchlist": await get_actress_watchlist(), "delay_seconds": delay_seconds}


_ACTRESS_REFRESH_FIELDS = ("refresh_order", "last_refresh_started", "last_checked", "last_error", "last_works", "latest_seen", "has_new_work", "new_work_ts", "new_work_title", "new_work_date")


_ACTRESS_NEW_WORK_FIELDS = ("has_new_work", "new_work_ts", "new_work_title", "new_work_date")


def _rename_actress_item(items, current, new_name):
    """Rename ``current`` to ``new_name`` (old name kept in aliases).

    Skipped (returns False) when another item already uses that name, either
    as its name or as an alias, so two entries never claim one actress.
    """
    old_name = current.get("name")
    for other in items:
        if other is current:
            continue
        if isinstance(other, str):
            other = {"name": other}
        if not isinstance(other, dict):
            continue
        names = [other.get("name")] + list(other.get("aliases") or [])
        if any(_same_actress_name(n, new_name) for n in names if n):
            print(f"ℹ️ actress rename skipped: {old_name!r} -> {new_name!r} (already used by {other.get('name')!r})")
            return False
    aliases = current.get("aliases") if isinstance(current.get("aliases"), list) else []
    for name in (old_name, new_name):
        if name and name not in aliases:
            aliases.append(name)
    current["aliases"] = aliases
    current["name"] = new_name
    print(f"ℹ️ actress renamed to JavLibrary name: {old_name!r} -> {new_name!r}")
    return True


async def _merge_actress_item(refreshed, include_new_work=False, rename_to=None):
    """Write refresh results for one actress into the current watchlist file.

    New-work badges are copied only when *this* refresh found the new work, so
    a badge the user cleared during a long refresh is not resurrected.
    ``rename_to`` (the JavLibrary star name) renames the item on the fresh
    data; returns the new name when it was applied, else None.
    """
    box = {}

    def _apply(data):
        items = data if isinstance(data, list) else []
        for current in items:
            if isinstance(current, dict) and _same_actress_name(current.get("name"), refreshed.get("name")):
                for key in _ACTRESS_REFRESH_FIELDS:
                    if key in _ACTRESS_NEW_WORK_FIELDS and not include_new_work:
                        continue
                    if key in refreshed:
                        current[key] = refreshed[key]
                    elif key == "last_error":
                        current.pop(key, None)
                if rename_to and _rename_actress_item(items, current, rename_to):
                    box["renamed"] = rename_to
                break
        # Actress removed meanwhile: do not resurrect it.
        return items
    await update_json(ACTRESS_WATCHLIST_FILE, [], _apply)
    return box.get("renamed")


async def scheduler_mark_run(prefix):
    now = scheduler_now()
    mark = {"last_run": int(now.timestamp()), "last_date": now.strftime("%Y-%m-%d")}

    def _apply(state):
        if not isinstance(state, dict):
            state = {}
        state.setdefault("scheduler", {})[prefix] = mark
        return state

    await update_json(RESOURCE_STATE_FILE, {}, _apply)
    return mark


async def remove_actress(name):
    name = str(name).strip()
    removed = []

    def _apply(data):
        items = data if isinstance(data, list) else []
        kept = [x for x in items if not (isinstance(x, dict) and (x.get("name") == name or name in (x.get("aliases") or []))) and x != name]
        removed.append(len(kept) != len(items))
        return kept

    await update_json(ACTRESS_WATCHLIST_FILE, [], _apply)
    return {"removed": bool(removed and removed[-1]), "watchlist": await get_actress_watchlist()}


def filter_actress_works(works, since="", count=5):
    if since:
        works = [w for w in works if (w.get("date") or "0000-00-00") >= since]
    return works[: max(1, min(int(count or 5), 50))]


# Never junk: subtitles, metadata and artwork.
JUNK_PROTECTED_EXTS = tuple(sorted(SUBTITLE_EXTENSIONS)) + (".nfo", ".jpg", ".jpeg", ".png", ".webp", ".gif")
# Anything that may be a video is only junk relative to the task's selected main video(s).
JUNK_VIDEO_EXTENSIONS = frozenset(MEDIA_EXTENSIONS | {
    '.m2ts', '.mts', '.m4v', '.mpg', '.mpeg', '.vob', '.3gp', '.divx', '.asf', '.f4v', '.ogv', '.mpe', '.m2v', '.dat',
})
JUNK_MAX_BYTES = 400 * 1024 ** 2


def _junk_candidates_for_layout(layout):
    """Junk inside one completed task's exact member list (sync; filesystem only).

    Videos count only when select_main_videos() succeeds for the task, the
    video is not selected, and it is smaller than the unselected share
    (total - selected + 1, the same rule post-scrape cleanup uses) and
    JUNK_MAX_BYTES. If selection refuses, no video is a candidate.
    """
    try:
        selection = select_main_videos(layout)
    except ValueError:
        selection = None
    selected = {str(v['path']) for v in (selection or {}).get('videos') or []}
    keep_min = None
    if selection:
        keep_min = max(1, int(selection['total_bytes']) - int(selection['selected_bytes']) + 1)
    out = []
    for member in layout.get('members') or []:
        item = Path(member)
        try:
            st = os.lstat(item)
        except OSError:
            continue
        lower = item.name.lower()
        if not stat.S_ISREG(st.st_mode) or _is_temp_download_name(lower) or lower.endswith(JUNK_PROTECTED_EXTS):
            continue
        if os.path.lexists(str(item) + '.aria2'):
            continue
        if st.st_size >= JUNK_MAX_BYTES:
            continue
        if item.suffix.lower() in JUNK_VIDEO_EXTENSIONS:
            if selection is None or str(item) in selected or st.st_size >= keep_min:
                continue
        out.append(str(item))
    return out


async def find_cleanup_candidates():
    """Small junk files (ads, .url, .txt …) inside *completed JAV tasks only*.

    Uses each task's exact member list from the downloader instead of walking
    the whole download tree, so other tasks, in-progress downloads and sorted
    output folders are never candidates.
    """
    client = await selected_download_client()
    tasks = await list_tasks("done", client, strict=True)
    found = []
    for task in tasks:
        detail = task
        if client == "gopeed" and task.get("id"):
            full = await gopeed_api(f"tasks/{quote(str(task['id']), safe='')}")
            data = full.get("data") if isinstance(full, dict) else None
            detail = data if isinstance(data, dict) and data else task
        if not classify_task_media(detail, client).get("jav_scrape_eligible"):
            continue
        try:
            _ensure_task_complete(client, detail)
            layout = await _task_layout_for_scrape(client, detail)
        except Exception:
            continue
        found.extend(await asyncio.to_thread(_junk_candidates_for_layout, layout))
    return sorted(set(found))


async def clean_junk_files(paths=None):
    """Delete confirmed junk candidates.

    ``paths`` (the list the user confirmed from a preview) is required and is
    re-checked against a fresh candidate list, so a stale confirmation cannot
    delete anything that is no longer junk.
    """
    if paths is None:
        raise ValueError("请先预览并确认要删除的文件")
    if isinstance(paths, (str, bytes)):
        paths = [paths]
    candidates = set(await find_cleanup_candidates())
    targets = [p for p in paths if p in candidates]
    def _clean():
        deleted = []
        for p in targets:
            try:
                st = os.lstat(p)
                if stat.S_ISREG(st.st_mode) and st.st_size < JUNK_MAX_BYTES:
                    os.remove(p); deleted.append(p)
            except Exception:
                pass
        return deleted
    deleted = await asyncio.to_thread(_clean)
    return {"deleted_count": len(deleted), "deleted": [os.path.basename(x) for x in deleted[:50]]}


async def health_summary():
    running = await task_display_rows("running")
    done = await list_tasks("done")
    codes = await get_code_watchlist()
    actresses = await get_actress_watchlist()
    cfg = await get_config_summary()
    state = await get_resource_state()
    settings = await get_settings()
    return {"gopeed": cfg, "gopeed_connection": await gopeed_connection_settings(False), "running_count": len(running), "done_count": len(done), "code_watchlist_count": len(codes), "actress_watchlist_count": len(actresses), "resource_update_count": len(state.get("updates", [])), "updates": state.get("updates", [])[:5], "actress_updates": state.get("actress_updates", [])[:5], "scheduler": state.get("scheduler", {}), "settings": settings}

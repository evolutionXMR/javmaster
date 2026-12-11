import asyncio
import base64
import os
import re
import secrets
import time
from urllib.parse import urljoin, urlparse
from typing import Annotated, Literal

import aiohttp
from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator

import app_core
import display_titles
import normal_media_service
import most_wanted
from html import escape
from downloader_webui import downloader_webui_url

# Interactive API docs are disabled: the app is reachable from the internet
# through a reverse proxy and the schema would document every unauthenticated
# entry point.
app = FastAPI(title="JavMaster", docs_url=None, redoc_url=None, openapi_url=None)
ASSETS_DIR = os.path.join(os.path.dirname(__file__), "assets")
if os.path.isdir(ASSETS_DIR):
    app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")
SESSION_COOKIE = "javmaster_session"
# Absolute lifetime: a session never outlives this, even when in use.
SESSION_TTL_SECONDS = 60 * 60 * 24 * 14
# Idle timeout (sliding): a session unused for this long is dropped.
SESSION_IDLE_SECONDS = 60 * 60 * 12
# last_seen is refreshed at most this often per session.
SESSION_TOUCH_INTERVAL_SECONDS = 60
SESSION_PRUNE_INTERVAL_SECONDS = 60
_last_session_prune = 0.0


class _SessionStore(dict):
    """sid -> {"expires": absolute expiry, "last_seen": last activity}.

    In memory: a restart logs everyone out. ``add``/``discard`` keep the old
    set-style API used by tests/tools.
    """

    def add(self, sid):
        now = time.time()
        self[sid] = {"expires": now + SESSION_TTL_SECONDS, "last_seen": now}

    def discard(self, sid):
        self.pop(sid, None)


SESSIONS = _SessionStore()
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
_login_failures: dict[str, list[float]] = {}
LOGIN_FAILURES_MAX_KEYS = 1000
# Wrong current-password attempts on /api/auth/password, keyed by session id.
_password_failures: dict[str, list[float]] = {}
# PBKDF2 checks are CPU heavy: at most two run at once.
_login_semaphore = asyncio.Semaphore(2)
auto_task = None
actress_refresh_task = None


class CodesPayload(BaseModel):
    codes: str


class ActressPayload(BaseModel):
    name: str


class ActressSeenPayload(BaseModel):
    name: str | None = None


class ResourcePushPayload(BaseModel):
    link: str
    code: str | None = None
    download_client: str | None = None
    infohash: str | None = None


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # Validation errors can contain the full submitted body, e.g. a malformed
    # object instead of a string. Never serialize request values or context.
    endpoint = request.scope.get("endpoint")
    model = getattr(endpoint, "__annotations__", {}).get("payload")
    if model == SettingsPayload or model == (SettingsPayload | None):
        return JSONResponse({"detail": "Invalid settings payload"}, status_code=422)
    if model == DisplayTitlesPayload:
        return JSONResponse({"detail": "Invalid display titles payload"}, status_code=422)
    return await request_validation_exception_handler(request, exc)


class SettingsPayload(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    title_translation_provider: Literal["google_v1", "mymemory", "deepl", "google_cloud", "azure", "local"] | None = None
    deepl_api_key: StrictStr | None = Field(default=None, repr=False)
    google_translate_api_key: StrictStr | None = Field(default=None, repr=False)
    azure_translate_key: StrictStr | None = Field(default=None, repr=False)
    azure_translate_region: StrictStr | None = None
    language: str | None = None
    title_translation_target: Literal["", "zh", "en", "ja"] | None = None
    web_title_translation_target: Literal["", "zh", "en", "ja"] | None = None
    discord_enabled: bool | None = None
    bot_token: str | None = None
    auto_code_search: bool | None = None
    auto_code_search_interval_min: int | None = None
    code_search_enabled: bool | None = None
    code_search_schedule_mode: str | None = None
    code_search_interval_hours: float | None = None
    code_search_daily_time: str | None = None
    actress_search_enabled: bool | None = None
    actress_search_schedule_mode: str | None = None
    actress_search_interval_hours: float | None = None
    actress_search_daily_time: str | None = None
    download_client: str | None = None
    gopeed_webui_url: str | None = None
    qbittorrent_webui_url: str | None = None
    aria2_webui_url: str | None = None
    gopeed_url: str | None = None
    gopeed_username: str | None = None
    gopeed_token: str | None = None
    gopeed_download_path: str | None = None
    qbittorrent_url: str | None = None
    qbittorrent_username: str | None = None
    qbittorrent_password: str | None = None
    qbittorrent_download_path: str | None = None
    aria2_url: str | None = None
    aria2_secret: str | None = None
    aria2_download_path: str | None = None
    preview_images: bool | None = None
    auto_remove_code_after_push: bool | None = None
    download_completion_notify_enabled: bool | None = None
    scrape_output_path: str | None = None
    shows_output_path: str | None = None
    movies_output_path: str | None = None
    scrape_remove_task_after_success: bool | None = None
    jellyfin_enabled: bool | None = None
    jellyfin_url: str | None = None
    jellyfin_api_key: str | None = None


class DisplayTitlesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    titles: list[Annotated[StrictStr, Field(min_length=1, max_length=display_titles.MAX_CHARS)]] = Field(
        min_length=1, max_length=display_titles.MAX_BATCH)

    @field_validator('titles')
    @classmethod
    def only_titles(cls, values):
        if not all(map(display_titles.safe_title, values)):
            raise ValueError('Expected movie titles, not paths or URLs')
        return values


class MediaSearchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: StrictStr | None = None
    kind: Literal["auto", "tv", "movie"] = "auto"
    year: StrictInt | None = None


class MediaPreviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search_token: StrictStr = Field(min_length=1)
    index: StrictInt = Field(ge=0)


class MediaApplyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_token: StrictStr = Field(min_length=1)
    confirm_move: StrictBool


class CleanPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool = False
    paths: list[StrictStr] | None = Field(default=None, max_length=100000)


class DeleteTaskPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_delete: StrictBool = False


class LoginPayload(BaseModel):
    username: str
    password: str


class PasswordPayload(BaseModel):
    current_password: str
    new_password: str
    username: str | None = None


def _session_alive(entry, now):
    if not isinstance(entry, dict):
        return False
    try:
        expires = float(entry.get("expires") or 0)
        last_seen = float(entry.get("last_seen") or 0)
    except (TypeError, ValueError):
        return False
    return now < expires and now - last_seen < SESSION_IDLE_SECONDS


def _prune_sessions(now=None, force=False):
    """Drop sessions past the absolute cap or the idle timeout (at most once a minute)."""
    global _last_session_prune
    now = time.time() if now is None else now
    if not force and now - _last_session_prune < SESSION_PRUNE_INTERVAL_SECONDS:
        return
    _last_session_prune = now
    for sid, entry in list(SESSIONS.items()):
        if not _session_alive(entry, now):
            SESSIONS.pop(sid, None)


def valid_session(request: Request):
    """True for a live session; also slides its idle timeout (sid stays the same)."""
    now = time.time()
    _prune_sessions(now)
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return False
    entry = SESSIONS.get(sid)
    if entry is None:
        return False
    if not _session_alive(entry, now):
        SESSIONS.pop(sid, None)
        return False
    if now - entry["last_seen"] >= SESSION_TOUCH_INTERVAL_SECONDS:
        entry["last_seen"] = now
    return True


def _client_key(request: Request):
    # Behind Nginx Proxy Manager the peer is the proxy; X-Real-IP / the first
    # X-Forwarded-For hop is the browser. Used only for login throttling.
    forwarded = (request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    peer = request.client.host if request.client else ""
    return forwarded or peer or "unknown"


def _recent_failures(key, store=None):
    store = _login_failures if store is None else store
    now = time.time()
    attempts = [t for t in store.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    if attempts:
        store[key] = attempts
    else:
        store.pop(key, None)
    return attempts


def _prune_failures(store=None):
    """Bound memory: drop keys whose failures have all expired."""
    store = _login_failures if store is None else store
    if len(store) <= LOGIN_FAILURES_MAX_KEYS:
        return
    now = time.time()
    for key in list(store):
        if not any(now - t < LOGIN_WINDOW_SECONDS for t in store.get(key, [])):
            store.pop(key, None)


def _reserve_attempt(store, key):
    """Count an attempt *before* the awaited check so parallel requests cannot
    all pass the limit check. Returns the stamp to release on success."""
    _prune_failures(store)
    if len(_recent_failures(key, store)) >= LOGIN_MAX_FAILURES:
        return None
    stamp = time.time()
    store.setdefault(key, []).append(stamp)
    return stamp


def _release_attempt(store, key, stamp):
    attempts = store.get(key)
    if attempts and stamp in attempts:
        attempts.remove(stamp)
    if not store.get(key):
        store.pop(key, None)


def _is_https(request: Request):
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
    return proto == "https"


def _new_session(request: Request, response: Response):
    sid = secrets.token_urlsafe(32)
    now = time.time()
    _prune_sessions(now, force=True)
    SESSIONS[sid] = {"expires": now + SESSION_TTL_SECONDS, "last_seen": now}
    response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax", secure=_is_https(request), max_age=SESSION_TTL_SECONDS)
    return sid


_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
CONTENT_SECURITY_POLICY = "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"


@app.middleware("http")
async def same_origin_guard(request: Request, call_next):
    """CSRF defence for cookie-authenticated API calls.

    Browsers always send Origin on cross-site POST/DELETE. If it is present it
    must match the host the request was sent to; SameSite=Lax alone does not
    cover other subdomains of the same site.
    """
    if request.method in _UNSAFE_METHODS and request.url.path.startswith("/api/"):
        origin = request.headers.get("origin") or ""
        if not origin:
            referer = request.headers.get("referer") or ""
            origin = referer
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            hosts = {h.strip().lower() for h in (request.headers.get("x-forwarded-host") or "").split(",") if h.strip()}
            hosts.add((request.headers.get("host") or "").lower())
            if origin_host not in hosts:
                return Response('{"detail":"Cross-origin request blocked"}', status_code=403, media_type="application/json")
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/api/"):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        # No script-src: the UI relies on inline scripts / handlers.
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    return response


async def require_auth(request: Request):
    if not valid_session(request):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")
    return "web"


def ok(data=None):
    return {"ok": True, "data": data}


async def _run_actress_refresh(mark_scheduler=False):
    global actress_refresh_task
    try:
        return await app_core.refresh_actress_works()
    except Exception as exc:
        # Do not re-raise: nobody awaits this background task, and the
        # scheduler run must still be marked below so a failing refresh waits
        # for the next interval instead of restarting every minute.
        print(f"actress refresh error: {exc!r}")
        return None
    finally:
        if mark_scheduler:
            try:
                await app_core.scheduler_mark_run("actress_search")
            except Exception as exc:
                print(f"actress refresh scheduler_mark_run error: {exc!r}")
        actress_refresh_task = None


def start_actress_refresh(mark_scheduler=False):
    global actress_refresh_task
    if actress_refresh_task and not actress_refresh_task.done():
        return False
    actress_refresh_task = asyncio.create_task(_run_actress_refresh(mark_scheduler=mark_scheduler))
    return True


async def auto_search_loop():
    while True:
        try:
            settings = await app_core.get_settings()
            state = await app_core.get_resource_state()
            # Code search and download-completion checks run in schedulers.py
            # (independent of Discord; the bot only broadcasts). The web loop
            # keeps actress-work refresh scheduling only.
            if app_core.scheduler_due(settings, state, "actress_search"):
                start_actress_refresh(mark_scheduler=True)
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"auto_search_loop error: {exc}")
            await asyncio.sleep(300)


@app.on_event("startup")
async def startup():
    global auto_task
    auto_task = asyncio.create_task(auto_search_loop())


@app.on_event("shutdown")
async def shutdown():
    if auto_task:
        auto_task.cancel()


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not valid_session(request):
        return HTMLResponse(LOGIN_HTML)
    return HTMLResponse(INDEX_HTML.replace('<!--wanted-tab-->', WANTED_TAB if most_wanted.enabled() else ''))


@app.get('/api/most-wanted')
async def api_most_wanted(_user=Depends(require_auth)):
    return await _wanted_response(False)


@app.post('/api/most-wanted/refresh')
async def api_most_wanted_refresh(_user=Depends(require_auth)):
    return await _wanted_response(True)


@app.get('/api/best-rated')
async def api_best_rated(_user=Depends(require_auth)):
    return await _wanted_response(False, 'best-rated')


@app.post('/api/best-rated/refresh')
async def api_best_rated_refresh(_user=Depends(require_auth)):
    return await _wanted_response(True, 'best-rated')


async def _work_status_rows(items, actors=()):
    # Chart cache contains upstream metadata only. Never persist user-specific badges.
    rows = [dict(item) for item in items]
    codes = [row.get('code') for row in rows]
    settings, watchlist, jellyfin_presence, download_presence = await asyncio.gather(
        app_core.get_settings(), app_core.get_code_watchlist(),
        app_core.jellyfin_codes_presence(codes), app_core.download_codes_presence(codes))
    watched = set(watchlist)
    for work in rows:
        display_titles.display.observe(work, actors)
        code = str(work.get("code", "")).upper()
        work["in_watchlist"] = code in watched
        jf = jellyfin_presence.get(code) or {}
        work["in_jellyfin"] = bool(jf.get("in_jellyfin"))
        work["jellyfin_item_name"] = jf.get("item_name") or ""
        work["jellyfin_unavailable"] = bool(jf.get("error") or jf.get("disabled"))
        dl = download_presence.get(code) or {}
        work["downloading"] = bool(dl.get("downloading"))
        work["download_done"] = bool(dl.get("download_done"))
        work["download_status"] = dl.get("download_status") or ""
        work["download_task_name"] = dl.get("download_task_name") or ""
        if not settings.get("preview_images", True):
            work["image"] = ""
    return rows, settings.get("preview_images", True)


async def _wanted_response(refresh, kind='most-wanted'):
    try:
        snapshot = await most_wanted.chart(refresh, kind)
    except PermissionError as exc:
        raise HTTPException(404, '榜单未启用') from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    rows, _ = await _work_status_rows(snapshot['items'])
    return ok({**snapshot, 'items': rows})


@app.post("/api/auth/login")
async def api_login(payload: LoginPayload, request: Request, response: Response):
    key = _client_key(request)
    # Reserve the attempt before the (slow, awaited) password check; it is
    # only released when the login succeeds.
    if _reserve_attempt(_login_failures, key) is None:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="登录失败次数过多，请 15 分钟后再试")
    async with _login_semaphore:
        valid = await app_core.verify_web_login(payload.username, payload.password)
    if not valid:
        await asyncio.sleep(1)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账号或密码错误")
    _login_failures.pop(key, None)
    _new_session(request, response)
    auth = await app_core.get_web_auth_settings()
    return ok({"username": payload.username, "uses_default_password": bool(auth.get("uses_default_password"))})


@app.post("/api/auth/logout")
async def api_logout(request: Request, response: Response):
    sid = request.cookies.get(SESSION_COOKIE)
    if sid:
        SESSIONS.pop(sid, None)
    response.delete_cookie(SESSION_COOKIE)
    return ok()


@app.post("/api/auth/password")
async def api_change_password(payload: PasswordPayload, request: Request, response: Response, _user=Depends(require_auth)):
    sid = request.cookies.get(SESSION_COOKIE) or ""
    stamp = _reserve_attempt(_password_failures, sid)
    if stamp is None:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="当前密码错误次数过多，请 15 分钟后再试")
    try:
        async with _login_semaphore:
            result = await app_core.change_web_password(payload.current_password, payload.new_password, payload.username)
    except Exception:
        _release_attempt(_password_failures, sid, stamp)
        raise
    if not result.get("ok"):
        error = str(result.get("error") or "密码修改失败")
        # Only a wrong current password counts towards the limit.
        if "当前密码" not in error:
            _release_attempt(_password_failures, sid, stamp)
        raise HTTPException(status_code=400, detail=error)
    _password_failures.pop(sid, None)
    # Log out every other session (e.g. a stolen cookie); keep this browser in.
    SESSIONS.clear()
    _new_session(request, response)
    return ok(result)


@app.get("/api/health")
async def api_health(_user=Depends(require_auth)):
    summary = await app_core.health_summary()
    for update in summary.get('actress_updates') or []:
        if isinstance(update, dict):
            display_titles.display.observe(update.get('work'), update.get('name'))
    if isinstance(summary.get("settings"), dict):
        summary = {**summary, "settings": _public_translation_settings(summary["settings"])}
    return ok(summary)


@app.post("/api/updates/seen")
async def api_updates_seen(_user=Depends(require_auth)):
    return ok(await app_core.mark_home_updates_seen())


@app.post("/api/watchlist/actresses/seen")
async def api_actress_updates_seen(payload: ActressSeenPayload | None = None, _user=Depends(require_auth)):
    return ok(await app_core.mark_actress_updates_seen(payload.name if payload else None))


@app.get("/api/downloader/open")
async def api_open_downloader(_user=Depends(require_auth)):
    # Resolve on every click, not from a possibly stale UI/settings cache.
    try:
        url = downloader_webui_url(await app_core.get_settings())
    except ValueError as exc:
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<title>打开下载器 / Open downloader</title><body><p>'
            + escape(str(exc)) + '</p><p>请返回 JavMaster 设置页检查下载器网页端地址。 / Check the downloader Web UI URL in JavMaster Settings.</p></body></html>',
            status_code=400, headers={"Cache-Control": "no-store"},
        )
    return RedirectResponse(url, status_code=307, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.get("/api/tasks/running")
async def api_running(_user=Depends(require_auth)):
    return ok(await app_core.task_display_rows("running"))


@app.get("/api/tasks/done")
async def api_done(_user=Depends(require_auth)):
    return ok(await app_core.task_display_rows("done"))


@app.post("/api/tasks/done/clear")
async def api_clear_done(_user=Depends(require_auth)):
    return ok(await app_core.clear_done_tasks())


@app.post("/api/tasks/{task_id}/delete")
async def api_delete_task(task_id: str, payload: DeleteTaskPayload | None = None, _user=Depends(require_auth)):
    # Deletes the task *and its files*: an explicit confirmation is required so
    # an old cached page / stray request cannot trigger it.
    if not payload or payload.confirm_delete is not True:
        raise HTTPException(status_code=400, detail="请确认删除：任务及其本地文件将被删除。")
    try:
        return ok(await app_core.delete_task(task_id, True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/{task_id}/scrape")
async def api_scrape_task(task_id: str, payload: SettingsPayload | None = None, _user=Depends(require_auth)):
    data = payload.model_dump(exclude_none=True) if payload else {}
    try:
        return ok(await app_core.scrape_completed_task(task_id, data.get("scrape_output_path")))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/api/tasks/{task_id}/media/search")
async def api_media_search(task_id: str, payload: MediaSearchPayload, _user=Depends(require_auth)):
    try:
        result = await normal_media_service.search(app_core, task_id, payload.query, payload.kind, payload.year)
        # Never observe the query (often derived from a filename), a preview path,
        # or Jellyfin library item names. Only remote movie metadata candidates.
        if (result.get('query') or {}).get('kind') == 'movie':
            for candidate in result.get('candidates') or []:
                if isinstance(candidate, dict) and candidate.get('ProviderIds'):
                    display_titles.display.observe({'title': candidate.get('Name')})
        return ok(result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/{task_id}/media/preview")
async def api_media_preview(task_id: str, payload: MediaPreviewPayload, _user=Depends(require_auth)):
    try:
        return ok(await normal_media_service.preview(app_core, task_id, payload.search_token, payload.index))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/{task_id}/media/apply")
async def api_media_apply(task_id: str, payload: MediaApplyPayload, _user=Depends(require_auth)):
    if not payload.confirm_move:
        raise HTTPException(status_code=400, detail="请确认移动：成功后将删除对应源文件。")
    try:
        return ok(await normal_media_service.apply(app_core, task_id, payload.preview_token))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/media/jobs/{job_id}")
async def api_media_job_status(job_id: str, _user=Depends(require_auth)):
    try:
        return ok(normal_media_service.job_status(job_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/{task_id}/pause")
async def api_pause_task(task_id: str, _user=Depends(require_auth)):
    try:
        return ok(await app_core.pause_task(task_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/{task_id}/resume")
async def api_resume_task(task_id: str, _user=Depends(require_auth)):
    try:
        return ok(await app_core.resume_task(task_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/watchlist/codes")
async def api_codes(_user=Depends(require_auth)):
    return ok(await app_core.watchlist_with_resource_state())


async def refresh_added_code_resources(codes):
    for code in codes or []:
        await app_core.refresh_code_resources(code)


@app.post("/api/watchlist/codes")
async def api_add_codes(payload: CodesPayload, background_tasks: BackgroundTasks, _user=Depends(require_auth)):
    res = await app_core.add_codes(payload.codes)
    # Return immediately so the left watchlist updates without waiting for slow Sukebei lookups.
    # Newly-added codes are refreshed in the background and the UI polls the list again shortly after.
    if res.get("added"):
        background_tasks.add_task(refresh_added_code_resources, res.get("added"))
    return ok(res)


@app.delete("/api/watchlist/codes/{code}")
async def api_remove_code(code: str, _user=Depends(require_auth)):
    return ok(await app_core.remove_code(code))


@app.post("/api/watchlist/codes/refresh")
async def api_refresh_codes(_user=Depends(require_auth)):
    return ok(await app_core.refresh_code_resources())


@app.get("/api/resources/{code}")
async def api_resources(code: str, min_gb: float | None = None, max_gb: float | None = None, keyword: str = "", _user=Depends(require_auth)):
    return ok(await app_core.search_sukebei(code, limit=50, min_gb=min_gb, max_gb=max_gb, keyword=keyword))


@app.post("/api/resources/push")
async def api_push_resource(payload: ResourcePushPayload, _user=Depends(require_auth)):
    try:
        return ok(await app_core.push_resource_to_downloader(payload.link, payload.code, payload.download_client, payload.infohash))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/watchlist/actresses")
async def api_actresses(_user=Depends(require_auth)):
    items = await app_core.get_actress_watchlist()
    for item in items:
        if isinstance(item, dict):
            names = [item.get('name'), *(item.get('aliases') or [])]
            display_titles.display.remember_actors(names)
            if item.get('has_new_work'):
                display_titles.display.observe({'title': item.get('new_work_title'), 'code': item.get('latest_seen')}, names)
    return ok(items)


ACTRESS_NAME_MAX_LEN = 100


@app.post("/api/watchlist/actresses")
async def api_add_actress(payload: ActressPayload, _user=Depends(require_auth)):
    from bot import actress_watch_mutation, fetch_actress_works, format_work_line, normalize_actress_query
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="女优名字不能为空")
    if len(name) > ACTRESS_NAME_MAX_LEN:
        raise HTTPException(status_code=400, detail=f"女优名字过长（最多 {ACTRESS_NAME_MAX_LEN} 个字符）")
    # Slow multi-source scrape first, outside the watchlist lock.
    canonical, works, matched_query, warning = await fetch_actress_works(name, limit=50)
    if warning:
        raise HTTPException(status_code=400, detail=warning)
    alias = normalize_actress_query(name)
    added, item, _latest = await app_core.mutate_actress_watchlist(
        actress_watch_mutation(canonical, alias, matched_query, works, last_works=works[:50] if works else []))
    if not added:
        return ok({"added": False, "item": item, "message": f"{canonical} 已存在"})
    return ok({"added": True, "item": item, "preview": format_work_line(works[0]) if works else ""})


@app.delete("/api/watchlist/actresses/{name}")
async def api_remove_actress(name: str, _user=Depends(require_auth)):
    return ok(await app_core.remove_actress(name))


@app.post("/api/watchlist/actresses/refresh")
async def api_refresh_actresses(_user=Depends(require_auth)):
    # Full actress refresh can take several minutes with multi-source scraping.
    # Run it in-process in the background so Nginx/OpenResty does not return 504.
    started = start_actress_refresh(mark_scheduler=False)
    return ok({"started": started, "running": True, "message": "女优作品刷新已在后台开始" if started else "女优作品刷新已经在运行"})


class ActressWorksRefreshPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    since: StrictStr = ""
    count: StrictInt = 5


def _find_actress_item(items, name):
    for item in items:
        aliases = set(item.get("aliases") or []) | {item.get("name")}
        if name == item.get("name") or name in aliases:
            return item
    return None


async def _actress_works_response(name, since, count, refresh):
    """Shared body of GET .../works (read-only) and POST .../works/refresh.

    Only ``refresh=True`` (the POST route) writes the watchlist cache. GET
    serves ``last_works`` and falls back to a live, unsaved fetch when the
    cache is missing or smaller than the requested count.
    """
    from bot import fetch_actress_works
    canonical = name
    matched_query = name
    works = []
    cache_hit = False
    try:
        requested_count = max(1, min(int(count or 5), 50))
    except Exception:
        requested_count = 5
    matched_item = _find_actress_item(await app_core.get_actress_watchlist(), name)
    if matched_item and not refresh:
        cached = matched_item.get("last_works") or []
        # Older cache entries were created with only 1-5 works. If the UI asks
        # for more than the cache holds, fetch live (GET does not save it).
        if cached and len(cached) >= requested_count:
            canonical = matched_item.get("name") or name
            matched_query = canonical
            works = cached
            cache_hit = True
    if not works:
        known = [w.get("code") for w in ((matched_item or {}).get("last_works") or []) if isinstance(w, dict)][:8]
        canonical, works, matched_query, warning = await fetch_actress_works(name, limit=max(requested_count, 50), known_codes=known)
        if warning:
            raise HTTPException(status_code=400, detail=warning)
        if refresh and matched_item and works:
            matched_item["last_checked"] = int(time.time())
            matched_item["last_works"] = works[:50]
            matched_item.pop("last_error", None)
            await app_core._merge_actress_item(matched_item)
    actors = [canonical, name, matched_query, *((matched_item or {}).get('aliases') or [])]
    filtered, preview_images = await _work_status_rows(app_core.filter_actress_works(works, since=since, count=count), actors)
    return ok({"canonical": canonical, "matched_query": matched_query, "preview_images": preview_images, "cache_hit": cache_hit, "works": filtered})


@app.get("/api/actresses/{name}/works")
async def api_actress_works(name: str, since: str = "", count: int = 5, refresh: str | None = None, _user=Depends(require_auth)):
    # GET is read-only: a cross-site link / prefetch must not trigger a
    # scrape that rewrites the watchlist. Refresh is POST .../works/refresh.
    if refresh is not None and refresh.strip().lower() not in {"", "0", "false", "no", "off"}:
        raise HTTPException(status_code=400, detail="refresh=true 已不支持 GET，请使用 POST /api/actresses/{name}/works/refresh")
    return await _actress_works_response(name, since, count, refresh=False)


@app.post("/api/actresses/{name}/works/refresh")
async def api_actress_works_refresh(name: str, payload: ActressWorksRefreshPayload | None = None, _user=Depends(require_auth)):
    payload = payload or ActressWorksRefreshPayload()
    return await _actress_works_response(name, payload.since, payload.count, refresh=True)


IMAGE_PROXY_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif", "image/avif"}
IMAGE_PROXY_MAX_BYTES = 15 * 1024 * 1024


def _image_proxy_target(url):
    """(url, referer) for an allowed cover-image URL, else None.

    Checked for the requested URL *and* every redirect hop, so a redirect can
    never point the proxy at another host (e.g. the LAN).
    """
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        return None
    if host in {"www.javbus.com", "javbus.com"}:
        return (url, "https://www.javbus.com/") if parsed.path.startswith("/pics/") else None
    if host == "pics.dmm.co.jp":
        return (url, "https://www.dmm.co.jp/") if parsed.path.startswith(("/digital/", "/mono/")) else None
    if host in {"imgsrc.dmm.com", "awsimgsrc.dmm.co.jp", "awsimgsrc.dmm.com"}:
        # DMM CDN; pics.dmm.co.jp redirects here (incl. the "now printing" placeholder).
        return (url, "https://www.dmm.co.jp/") if parsed.path.startswith("/pics") else None
    if host in {"avwikidb.com", "www.avwikidb.com"}:
        return url, "https://avwikidb.com/"
    if re.fullmatch(r"c\d+\.jdbstatic\.com", host):
        return (url, "https://javdb.com/") if parsed.path.startswith("/covers/") else None
    return None


IMAGE_PROXY_MAX_REDIRECTS = 3


def encode_cover_token(url):
    """Opaque, URL-safe token for a cover URL.

    The cover is requested as /api/cover/<token> so the upstream URL never
    appears in the browser's request. Keyword-based web filters / ad blockers
    otherwise drop requests whose URL contains e.g. "/mono/movie/adult/".
    """
    return base64.urlsafe_b64encode(str(url).encode("utf-8")).decode("ascii").rstrip("=")


def decode_cover_token(token):
    token = str(token or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,2000}", token):
        return None
    try:
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
    except Exception:
        return None


@app.get("/api/cover/{token}")
@app.get("/api/cover/v2/{token}")
async def api_cover(token: str, _user=Depends(require_auth)):
    url = decode_cover_token(token)
    if not url:
        raise HTTPException(status_code=400, detail="Bad cover token")
    return await _proxy_image(url)


@app.get("/api/image-proxy")
async def api_image_proxy(url: str, _user=Depends(require_auth)):
    """Proxy allowed cover images so browsers do not hit hotlink/CORS issues."""
    return await _proxy_image(url)


async def _proxy_image(url):
    try:
        target = _image_proxy_target(url)
    except ValueError:
        # urlparse().port raises on a malformed port (e.g. ":99999", ":x").
        target = None
    if not target:
        raise HTTPException(status_code=400, detail="Unsupported image URL")
    try:
        async with aiohttp.ClientSession() as session:
            current, referer = target
            for _ in range(IMAGE_PROXY_MAX_REDIRECTS + 1):
                headers = {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                    "Referer": referer,
                    "Accept": "image/avif,image/webp,image/apng,image/*;q=0.8",
                }
                # Redirects are followed manually so each hop is re-validated.
                async with session.get(current, headers=headers, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location") or ""
                        try:
                            nxt = _image_proxy_target(urljoin(current, location))
                        except ValueError:
                            nxt = None
                        if not nxt:
                            raise HTTPException(status_code=502, detail="Image redirect to unsupported host")
                        # Each hop gets the Referer its own host expects.
                        current, referer = nxt
                        continue
                    if resp.status != 200:
                        raise HTTPException(status_code=502, detail=f"Image fetch failed: {resp.status}")
                    content_type = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
                    if content_type not in IMAGE_PROXY_TYPES:
                        raise HTTPException(status_code=502, detail="Upstream did not return a supported image")
                    declared = resp.headers.get("Content-Length")
                    if declared and declared.isdigit() and int(declared) > IMAGE_PROXY_MAX_BYTES:
                        raise HTTPException(status_code=502, detail="Image too large")
                    # StreamReader.read(n) returns only what is buffered so far;
                    # read chunks until EOF to get the whole image.
                    chunks, size = [], 0
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        size += len(chunk)
                        if size > IMAGE_PROXY_MAX_BYTES:
                            raise HTTPException(status_code=502, detail="Image too large")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    if declared and declared.isdigit() and int(declared) != len(body):
                        raise HTTPException(status_code=502, detail="Image download incomplete")
                    break
            else:
                raise HTTPException(status_code=502, detail="Too many image redirects")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Image fetch failed: {exc}")
    return Response(content=body, media_type=content_type, headers={"Cache-Control": "private, max-age=604800"})


def _public_translation_settings(settings):
    public = dict(settings)
    for name in ("deepl_api_key", "google_translate_api_key", "azure_translate_key"):
        present = bool(public.pop(name, None))
        public[name + "_set"] = bool(public.get(name + "_set", present))
    return public


class _DisplayRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request):
            # Authorize before FastAPI decodes JSON; bound even chunked bodies
            # without Content-Length. Other API routes keep their own contracts.
            await require_auth(request)
            if request.headers.get('sec-fetch-site') == 'cross-site':
                raise HTTPException(403, 'Cross-site request blocked')
            if request.query_params:
                raise HTTPException(422, 'Unexpected query parameters')
            if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
                raise HTTPException(415, 'Expected JSON')
            size = 0

            async def receive():
                nonlocal size
                message = await request.receive()
                size += len(message.get('body', b''))
                if size > 80 * 1024:
                    raise HTTPException(413, 'Display titles payload too large')
                return message

            return await handler(Request(request.scope, receive))
        return bounded


_display_router = APIRouter(route_class=_DisplayRoute)


@_display_router.post("/api/display-titles/translate")
async def api_translate_display_titles(payload: DisplayTitlesPayload, response: Response, _user=Depends(require_auth)):
    response.headers['Cache-Control'] = 'no-store'
    return ok(await display_titles.display.translate(payload.titles, app_core.display_translation_preferences))


app.include_router(_display_router)


@app.get("/api/settings")
async def api_get_settings(_user=Depends(require_auth)):
    return ok(_public_translation_settings(await app_core.get_settings()))


@app.post("/api/settings")
async def api_save_settings(payload: SettingsPayload, _user=Depends(require_auth)):
    try:
        settings = await app_core.save_settings(payload.model_dump(exclude_none=True))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid settings") from None
    except Exception:
        # Do not let a storage exception containing request data reach access logs.
        raise HTTPException(status_code=500, detail="Could not save settings") from None
    public = _public_translation_settings(settings)
    typed_keys = (payload.deepl_api_key, payload.google_translate_api_key, payload.azure_translate_key)
    if public.get("warnings") and any(key and key in str(public["warnings"]) for key in typed_keys):
        public["warnings"] = ["部分设置未保存 / Some settings were not saved"]
    return ok(public)


@app.post("/api/gopeed/test")
async def api_test_gopeed(payload: SettingsPayload, _user=Depends(require_auth)):
    return ok(await app_core.test_gopeed_connection(payload.model_dump(exclude_none=True)))


@app.post("/api/qbittorrent/test")
async def api_test_qbittorrent(payload: SettingsPayload, _user=Depends(require_auth)):
    return ok(await app_core.test_qbittorrent_connection(payload.model_dump(exclude_none=True)))


@app.post("/api/aria2/test")
async def api_test_aria2(payload: SettingsPayload, _user=Depends(require_auth)):
    return ok(await app_core.test_aria2_connection(payload.model_dump(exclude_none=True)))


@app.post("/api/jellyfin/test")
async def api_test_jellyfin(payload: SettingsPayload, _user=Depends(require_auth)):
    return ok(await app_core.test_jellyfin_connection(payload.model_dump(exclude_none=True)))


@app.post("/api/check")
async def api_check(_user=Depends(require_auth)):
    from bot import perform_nyaa_check
    pushed, logs = await perform_nyaa_check()
    return ok({"pushed": pushed, "logs": logs})


@app.get("/api/clean/preview")
async def api_clean_preview(_user=Depends(require_auth)):
    paths = list(await app_core.find_cleanup_candidates())
    return ok({"paths": paths, "count": len(paths)})


@app.post("/api/clean")
async def api_clean(payload: CleanPayload | None = None, _user=Depends(require_auth)):
    # Only the exact, previewed and confirmed list is passed on; app_core
    # re-checks it against a fresh candidate list before deleting.
    if not payload or payload.confirm is not True:
        raise HTTPException(status_code=400, detail="请先预览并确认要清理的文件。")
    if payload.paths is None:
        raise HTTPException(status_code=400, detail="缺少要清理的文件列表（paths）。")
    try:
        return ok(await app_core.clean_junk_files(list(payload.paths)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


LOGIN_HTML = r'''
<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>登录 · JavMaster</title>
<style>
:root{color-scheme:dark;--bg:#171817;--panel:#212220;--field:#191a18;--text:#f4f0e7;--muted:#beb9ae;--brand:#f4c56b;--hover:#ffda94;--ink:#25231d;--line:#464640;--edge:#86847a;--danger:#ffb4a2;--radius:4px;--mono:ui-monospace,Consolas,monospace;--display:Georgia,'Songti SC','Noto Serif CJK SC',serif;--gutter:clamp(1rem,4vw,3.5rem)}
*{box-sizing:border-box}body{margin:0;min-height:100vh;min-height:100svh;padding:0 var(--gutter);display:flex;flex-direction:column;background:var(--bg);color:var(--text);font:1rem/1.5 system-ui,'PingFang SC','Microsoft YaHei',sans-serif}
header,main{width:min(100%,70rem);margin-inline:auto}.mast,.languages,.edge,.submit{display:flex;align-items:center;justify-content:space-between}.mast{gap:1rem;padding-block:1rem;border-bottom:1px solid var(--line)}.brand{display:inline-flex;align-items:center;gap:.6rem;font:bold 1.5rem/1 var(--display);letter-spacing:-.04em}.mark{width:1.25rem;height:1rem;border:solid var(--brand);border-width:4px 2px;border-radius:2px;transform:skew(-12deg)}
.languages{border:1px solid var(--line);border-radius:var(--radius);padding:2px;gap:2px}button,input{font:inherit}button{cursor:pointer}.languages button{min-width:44px;min-height:44px;padding:0 .65rem;color:var(--muted);background:none;border:0;border-radius:2px;font-size:.875rem}.languages button:hover{color:var(--text);background:var(--panel)}.languages button[aria-pressed=true]{font-weight:700;color:var(--ink);background:var(--brand)}:focus-visible{outline:3px solid var(--brand);outline-offset:3px}
main{flex:1;display:grid;align-content:center;padding-block:clamp(1.5rem,7vh,5rem)}.gate{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr);background:var(--panel);border:1px solid var(--line)}
.film{background:var(--brand);color:var(--ink);display:grid;grid-template-rows:auto 1fr auto;min-width:0;padding:0 clamp(1rem,3vw,2.5rem);overflow:hidden}.edge{gap:1rem;padding-block:.85rem;font:700 .72rem/1.3 var(--mono);letter-spacing:.08em}.edge::after{content:'';height:.36rem;flex:1;background:repeating-linear-gradient(90deg,currentColor 0 .55rem,transparent .55rem 1.4rem)}.frame{position:relative;display:grid;place-items:center;border-block:1px solid currentColor;overflow:hidden;min-height:16rem}.frame svg{display:block;width:100%;height:100%;position:absolute;inset:0}.frame text{font:500 195px Georgia,serif;fill:currentColor}.caption{position:absolute;inset:auto auto .8rem 0;font:700 .75rem/1.3 var(--mono);letter-spacing:.06em}
form{align-self:center;width:100%;min-width:0;padding:clamp(1.5rem,4.5vw,4rem)}.eyebrow{margin:0 0 .75rem;color:var(--brand);font:600 .75rem/1.5 var(--mono);letter-spacing:.12em;text-transform:uppercase}h1{font:500 clamp(2.4rem,4vw,3.6rem)/1.14 var(--display);margin:0 0 2rem;letter-spacing:-.04em}label{display:block;margin:.95rem 0 .4rem;font-weight:600}input{display:block;width:100%;min-height:48px;padding:.65rem .85rem;border:1px solid var(--edge);border-radius:var(--radius);background:var(--field);color:var(--text)}.submit{width:100%;min-height:48px;margin-top:1.65rem;padding:.7rem 1rem;border:1px solid transparent;border-radius:var(--radius);background:var(--brand);color:var(--ink);font-weight:750}.submit:hover:not(:disabled){background:var(--hover)}.submit:active:not(:disabled){transform:translateY(1px)}.submit:disabled{filter:saturate(.45);cursor:wait}.err{color:var(--danger);overflow-wrap:anywhere;font-size:.95rem}.err:not(:empty){border-inline-start:2px solid currentColor;padding-inline-start:.75rem;margin-top:1rem}
@media(max-width:43rem){.gate{grid-template-columns:minmax(0,1fr)}main{align-content:start}.film{grid-template-rows:auto auto}.frame{min-height:5rem}.frame svg{left:auto;right:0;width:48%;transform:scale(1.7)}.caption{top:50%;bottom:auto;transform:translateY(-50%)}.edge:last-child{display:none}form{padding:1.5rem}h1{margin-bottom:1.4rem}.mast{padding-block:.65rem}}
@media(prefers-reduced-motion:reduce){.submit:active:not(:disabled){transform:none}}
</style></head><body>
<header class="mast"><span class="brand"><span class="mark" aria-hidden="true"></span>JavMaster</span><div class="languages" role="group" aria-label="界面语言 / Interface language"><button type="button" data-lang="zh" lang="zh-CN" aria-pressed="true">中文</button><button type="button" data-lang="en" lang="en" aria-pressed="false">English</button></div></header>
<main><div class="gate"><div class="film" aria-hidden="true">
  <div class="edge">JM &nbsp; / &nbsp; 35</div>
  <div class="frame"><svg viewBox="0 0 400 320" focusable="false" aria-hidden="true"><g fill="none" stroke="currentColor"><path d="M200 -100V420M-150 160H550" opacity=".35"/><path d="M200 160V-100L550 -100Z" fill="currentColor" opacity=".08"/><circle cx="200" cy="160" r="119"/><circle cx="200" cy="160" r="109"/></g><text x="200" y="226" text-anchor="middle">8</text></svg><span class="caption" data-copy="leader">倒计时片头</span></div>
  <div class="edge">08 &nbsp; ◆</div>
</div><form id="loginForm" method="post" aria-labelledby="heading">
  <p class="eyebrow" data-copy="archive">电影档案室</p><h1 id="heading" data-copy="title">登录</h1>
  <label for="username" data-copy="username">账号</label><input id="username" name="username" autocomplete="username" autocapitalize="none" spellcheck="false" value="admin">
  <label for="password" data-copy="password">密码</label><input id="password" name="password" type="password" autocomplete="current-password" autofocus>
  <button class="submit" id="btn" type="submit" disabled><span id="action">登录</span><span aria-hidden="true">→</span></button>
  <div id="err" class="err" role="alert" aria-atomic="true"></div>
  <noscript><p>请启用 JavaScript 以登录。<br><span lang="en">Enable JavaScript to sign in.</span></p></noscript>
</form></div></main>
<script>
(() => {
  const copy = {
    zh:{archive:'电影档案室',leader:'倒计时片头',title:'登录',username:'账号',password:'密码',busy:'正在登录…',invalid:'账号或密码错误',limited:'登录失败次数过多，请 15 分钟后再试',failed:'登录失败，请重试。',network:'无法连接到服务器，请检查网络后重试。'},
    en:{archive:'Film archive',leader:'COUNTDOWN LEADER',title:'Sign in',username:'Username',password:'Password',busy:'Signing in…',invalid:'Incorrect username or password.',limited:'Too many sign-in attempts. Try again in 15 minutes.',failed:'Sign-in failed. Please try again.',network:'Cannot reach the server. Check your connection and try again.'}
  };
  const el = id => document.getElementById(id), form = el('loginForm'), btn = el('btn'), err = el('err');
  const switches = document.querySelectorAll('[data-lang]');
  let lang = 'zh', errorKey = '', errorDetail = '', busy = false;
  try { if (localStorage.getItem('jm-login-lang') === 'en') lang = 'en'; } catch (_) {}
  function renderStatus() {
    el('action').textContent = copy[lang][busy ? 'busy' : 'title'];
    err.textContent = errorDetail || copy[lang][errorKey] || '';
  }
  function renderLanguage() {
    document.documentElement.lang = lang === 'en' ? 'en' : 'zh-CN';
    document.title = copy[lang].title + ' · JavMaster';
    switches.forEach(b => b.setAttribute('aria-pressed',String(b.dataset.lang === lang)));
    document.querySelectorAll('[data-copy]').forEach(n => { n.textContent = copy[lang][n.dataset.copy]; });
    renderStatus();
  }
  switches.forEach(b => b.addEventListener('click', () => {
    lang = b.dataset.lang;
    try { localStorage.setItem('jm-login-lang',lang); } catch (_) {}
    renderLanguage();
  }));
  form.addEventListener('submit', async e => {
    e.preventDefault();
    if (busy) return;
    busy = true; btn.disabled = true; errorKey = ''; errorDetail = ''; renderStatus();
    try {
      const r = await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:el('username').value,password:el('password').value})});
      if (r.ok) { location.href='/'; return; }
      const body = await r.json().catch(() => null);
      const detail = body && typeof body.detail === 'string' ? body.detail : '';
      if (detail === copy.zh.invalid || (!detail && r.status === 401)) errorKey = 'invalid';
      else if (detail === copy.zh.limited || (!detail && r.status === 429)) errorKey = 'limited';
      else { errorKey = 'failed'; errorDetail = detail; }
    } catch (_) { errorKey = 'network'; }
    finally { busy = false; btn.disabled = false; renderStatus(); }
  });
  renderLanguage(); btn.disabled = false;
})();
</script></body></html>
'''

WANTED_TAB = """<button class="tab" onclick="showTab('wanted')" data-i18n="wanted">最想要</button><button class="tab" onclick="showTab('rated')" data-i18n="rated">高评价</button>"""
INDEX_HTML = r'''
<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>JavMaster</title>
<style>
:root{
 color-scheme:dark;--bg:#141513;--rail:#181916;--panel:#1e201d;--field:#151613;--raised:#292b25;--line:#3d3f35;--edge:#626458;
 --text:#f2efe5;--muted:#b8b9ab;--dim:#a2a497;--brand:#efbf59;--ink:#211b0e;--gold-bg:#332e21;--gold-edge:#77613a;--ok:#a1d9b5;--green-bg:#26372c;
 --warn:var(--brand);--danger:#f4a69c;--red-bg:#362724;--violet:#ddc1f5;--violet-bg:#352d3e;--cool:#abd4df;--qr:#fff;--veil:rgb(8 9 7 / 78%);--flag-red:#cf3442;--flag-yellow:#ffdf60;--flag-blue:#253f71;
 --serif:Georgia,'Songti SC','Noto Serif CJK SC',serif;--sans:system-ui,'PingFang SC','Microsoft YaHei',sans-serif;--mono:ui-monospace,'SFMono-Regular',Consolas,monospace;
 --radius:8px;--small:5px;--pad:clamp(16px,2vw,28px);--rail-width:206px;--bar:68px;--shadow:0 18px 56px var(--veil)
}
*,*::before,*::after{box-sizing:border-box}html{scroll-padding-top:calc(var(--bar) + 14px)}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.58 var(--sans);overflow-wrap:anywhere}
h1,h2,h3,p{margin:0}h1,h2,h3{line-height:1.23}h2{font-size:clamp(19px,1.7vw,25px);font-weight:650;letter-spacing:-.03em}h3{font-size:17px;font-weight:650}p+p{margin-top:.65em}a{color:var(--brand);text-underline-offset:3px}a:hover{text-decoration:underline}hr{border:0;border-top:1px solid var(--line);margin:24px 0}::selection{background:var(--brand);color:var(--ink)}
button,input,select,a.subtab{font:inherit}button,a.subtab,.supportLink{min-height:44px;min-width:44px;padding:8px 14px;border:1px solid transparent;border-radius:var(--small);font-size:14px;font-weight:650;line-height:1.35;cursor:pointer;background:var(--brand);color:var(--ink);transition:background-color .14s,border-color .14s}
button:hover:not(:disabled),.supportLink:hover{filter:brightness(1.1)}button:active:not(:disabled){transform:translateY(1px)}button.secondary,.sortBtn,a.subtab,.subtab{background:var(--raised);border-color:var(--line);color:var(--text)}button.secondary:hover,.sortBtn:hover,.subtab:hover{border-color:var(--edge)}button.danger{background:var(--red-bg);color:var(--danger);border-color:var(--line)}button:disabled,.addedBtn{background:var(--raised);color:var(--muted);cursor:not-allowed}.busy:disabled{cursor:wait}a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,[tabindex]:focus-visible{outline:2px solid var(--brand);outline-offset:3px}
header{position:fixed;inset:0 0 auto;height:var(--bar);background:var(--rail);border-bottom:1px solid var(--line);z-index:5;display:flex;align-items:center;gap:20px;padding:0 var(--pad)}.brandRow,.languageSwitch,.crumb,.row,.subtabs,.supportActions{display:flex;align-items:center}.brandRow{gap:10px;flex:0 0 calc(var(--rail-width) - var(--pad))}.brandRow h1{font:600 25px/1 var(--serif);letter-spacing:-.055em}.brandMark{width:31px;height:31px;color:var(--brand)}.languageSwitch{position:absolute;right:var(--pad);gap:3px}.languageSwitch button{background:transparent;color:var(--muted);padding:6px 10px}.languageSwitch [aria-pressed="true"]{border-color:var(--line);background:var(--raised);color:var(--text)}#languageStatus:not(:empty){position:fixed;top:var(--bar);right:var(--pad);background:var(--red-bg);color:var(--danger);padding:8px;z-index:6}.crumb{gap:12px;color:var(--dim);font-size:13px}.crumb b{color:var(--text);font-weight:500}.crumb i{font-style:normal;color:var(--edge)}
.rail{position:fixed;top:var(--bar);left:0;bottom:0;width:var(--rail-width);background:var(--rail);border-right:1px solid var(--line);padding:27px 13px 14px;overflow:auto;display:flex;flex-direction:column}.railLabel,.folio,.eyebrow,.railFoot{font:600 11px/1.5 var(--mono);letter-spacing:.14em;text-transform:uppercase;color:var(--dim)}.railLabel{margin:0 13px 14px}.tabs{display:grid;gap:3px}.tab{display:flex;align-items:center;gap:11px;text-align:left;color:var(--muted);background:transparent;padding:10px 13px;font-weight:540;min-height:44px}.tab::before{content:"";width:17px;height:17px;flex:none;background:currentColor;mask:var(--icon) center/contain no-repeat}.tab:hover{background:var(--raised);color:var(--text)}.tab.active{background:var(--gold-bg);color:var(--brand);box-shadow:inset 3px 0 var(--brand);font-weight:680}.tab[data-i18n="contactSponsor"]{margin-top:18px}.railFoot{margin:auto 12px 0;padding-top:32px;display:flex;align-items:center;gap:9px}.perfs{display:inline-block;width:31px;height:6px;background:repeating-linear-gradient(90deg,var(--gold-edge) 0 5px,transparent 5px 9px)}.menuToggle,.drawerHead{display:none}.skip{position:fixed;top:-100px;padding:9px;background:var(--panel);z-index:9}.skip:focus{top:8px}
main.wrap{margin:var(--bar) 0 0 var(--rail-width);padding:clamp(22px,3.2vw,54px) clamp(16px,3.2vw,60px) 80px}.canvas{max-width:1510px;margin:0 auto}.page{display:none}.page.active{display:block}.pageHead{position:relative;margin-bottom:22px;padding-bottom:20px;border-bottom:1px solid var(--line)}.pageHead h2,.hero h2{font:500 clamp(32px,3.4vw,54px)/1.14 var(--serif);letter-spacing:-.045em}.eyebrow{color:var(--brand);display:flex;align-items:center;gap:9px;margin-bottom:12px}.eyebrow::before{content:"";height:2px;width:21px;background:var(--brand)}.pageNote,.hero p{color:var(--muted);margin-top:9px;max-width:48em}.hero{position:relative;isolation:isolate;overflow:hidden;border:1px solid var(--gold-edge);border-radius:var(--radius);background:var(--gold-bg);min-height:195px;display:flex;align-items:center;padding:clamp(22px,3vw,44px);margin-bottom:22px}.heroCopy{width:66%;position:relative}.hero h2{font-size:clamp(34px,4.1vw,67px)}.reelArt{position:absolute;right:0;top:0;height:100%;width:35%;color:var(--brand);z-index:-1}.hero::after{content:"";position:absolute;inset:auto 0 0;height:4px;background:repeating-linear-gradient(90deg,var(--gold-edge) 0 7px,transparent 7px 16px);opacity:.6}
.grid,.two,.supportGrid,.chartGrid{display:grid;gap:14px}.grid{grid-template-columns:minmax(0,1.55fr) repeat(3,minmax(0,1fr))}.two{grid-template-columns:minmax(235px,.82fr) minmax(0,2fr);align-items:start}.card,.supportBox{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:var(--pad);min-width:0}.section{margin-top:18px}.card>h2,.card>h3{margin-bottom:15px}.row,.subtabs{gap:9px;flex-wrap:wrap;min-width:0}.row>*{max-width:100%}.card .row>h2:first-child{margin-right:auto}.muted{color:var(--muted)}.folio{color:var(--dim)}.num{font:500 clamp(28px,3.2vw,49px)/1.15 var(--mono);letter-spacing:-.065em;font-variant-numeric:tabular-nums;margin-top:17px}#cards .card{padding:18px 20px;border-top:2px solid var(--edge)}#cards .card:first-child{border-top-color:var(--gold-edge)}#cards .card>.muted:first-child{font-size:13px;font-weight:600}#cards .card>.muted:last-child:not(:first-child){font:12px/1.6 var(--mono);margin-top:6px}.clientName{font:650 clamp(19px,1.8vw,29px)/1.3 var(--sans);letter-spacing:-.04em}.clientName small{font:600 12px var(--mono);letter-spacing:.02em;white-space:nowrap}.ok{color:var(--ok)}.warn{color:var(--warn)}
#updates{border-top:1px solid var(--line);padding-top:16px}.emptyState,#updates>.muted:only-child,.downloadPane>div>p.muted:only-child,#codeList>p.muted,#actressList>p.muted,#works>p.muted{display:block;color:var(--muted);background:var(--field);border:1px dashed var(--line);border-radius:var(--small);padding:22px 16px}.updatesRow{padding:9px 0;border-bottom:1px solid var(--line)}.updatesRow:last-child{border-bottom:0}.pill{display:inline-flex;align-items:center;gap:3px;margin:2px 3px 2px 0;padding:3px 7px;border:1px solid var(--line);border-radius:4px;font:600 12px/1.5 var(--sans);background:var(--raised);color:var(--muted)}.pill.ok{color:var(--ok);background:var(--green-bg)}.pill.warn,.newBadge{color:var(--brand);background:var(--gold-bg)}.pill.watchlistBadge,.pill.mediaJav{color:var(--violet);background:var(--violet-bg)}.pill.mediaTv,.pill.doneBadge{color:var(--cool)}
input,select{color:var(--text);background:var(--field);border:1px solid var(--edge);border-radius:var(--small);padding:9px 12px;min-height:44px;min-width:0;max-width:100%;accent-color:var(--brand)}input::placeholder{color:var(--dim)}input[type=checkbox]{width:18px;height:18px;min-height:0;vertical-align:middle;margin:0 5px 0 0}label:has(input[type=checkbox]){display:inline-flex;align-items:center;min-height:44px;gap:5px}#minGb,#maxGb,#workCount{width:95px}#kw{width:155px}#codesInput,#actressInput{flex:1 1 115px;width:0}.wideInput{width:min(100%,29em)}.statusLine:not(:empty){margin-top:10px}.statusLine:empty{display:none}#settings .card>.row+.row{margin-top:12px}#settings .card.section .row{margin-bottom:12px}#settings .card .card{background:var(--field)}#settings p,.supportIntroCard p,#mediaScrapeDialog p{line-height:1.65;margin:10px 0;max-width:85ch}#settings h3{margin:0 0 12px}#settingsSave{margin-top:15px}#titleTranslationDetails{border-left:2px solid var(--gold-edge);padding:0 14px;margin-top:15px}
.downloadPane,.chartGrid{margin-top:14px}#running,#done,#resources{max-width:100%;overflow:auto}.subtab,a.subtab{display:inline-flex;align-items:center}.subtab.active,.sortBtn.active{background:var(--gold-bg);color:var(--brand);border-color:var(--gold-edge)}table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{text-align:left;vertical-align:top;padding:12px 10px;border-bottom:1px solid var(--line)}th{color:var(--muted);font-size:12px;font-weight:600;background:var(--field)}td{font-size:14px}tbody tr:hover{background:var(--raised)}.name{overflow-wrap:anywhere}td button{margin:0 3px 3px 0}.sortBtn{font-size:12px;padding:4px 8px}pre{line-height:1.55;font-family:var(--mono);white-space:pre-wrap;background:var(--field);border:1px solid var(--line);border-radius:var(--small);padding:14px;max-height:320px;overflow:auto}
.codeItem{position:relative;padding:12px 56px 12px 13px;border:1px solid var(--line);border-radius:var(--small);margin-top:6px;cursor:pointer;min-height:52px;background:var(--field)}.codeItem:hover{border-color:var(--edge)}.codeItem.active{background:var(--gold-bg);border-color:var(--gold-edge);box-shadow:inset 3px 0 var(--brand)}.codeItem b,.workCard b,#selectedCode{font-family:var(--mono)}.codeItem .muted{font-size:13px}.codeItem .danger{position:absolute;top:3px;right:4px;min-width:44px;background:transparent;border:0;color:var(--danger);font:22px var(--sans)}.hot:not(.active){border-left-color:var(--ok)}.newWork:not(.active){border-left-color:var(--brand)}.chartGrid{grid-template-columns:repeat(auto-fill,minmax(min(100%,176px),1fr))}.chartEntry{display:flex;flex-direction:column;border-radius:var(--small);background:var(--field);padding:12px}.chartEntry>a{display:block;text-decoration:none;color:var(--text)}.chartEntry>a:hover strong{text-decoration:underline}.chartEntry strong{display:block;margin:9px 0 6px;color:var(--brand);font:600 14px var(--mono)}.chartEntry .row{margin-top:auto;padding-top:12px}.jacket{display:block;width:100%;aspect-ratio:3/4;object-fit:contain;background:var(--bg)}.workCard{display:grid;grid-template-columns:minmax(85px,120px) minmax(0,1fr);gap:15px;margin-bottom:9px;background:var(--field);border-radius:var(--small);padding:12px}.workCard.noCover{grid-template-columns:1fr}.workCover{width:100%;height:170px;object-fit:cover;object-position:100% 50%;border-radius:var(--small);background:var(--bg)}.workCover.empty{display:none}[data-display-hint]{margin:12px 0}[data-display-hint] button{font-size:13px;color:var(--muted)}
.supportGrid{grid-template-columns:repeat(4,minmax(0,1fr))}.supportBox{display:flex;flex-direction:column;gap:13px;padding:16px;text-align:center}.supportQrBtn{width:100%;height:245px;background:var(--qr);padding:10px;cursor:zoom-in}.supportQr{width:100%;height:100%;display:block;object-fit:contain}.supportActions{justify-content:center;margin-top:auto;min-height:44px}.supportLink{text-decoration:none;display:grid;place-items:center;width:100%}.supportHint{color:var(--muted);font-size:13px}.supportIntroCard h3{margin:16px 0 6px}.srOnly{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
dialog{color:var(--text);background:var(--panel);border:1px solid var(--edge);border-radius:var(--radius);box-shadow:var(--shadow);padding:var(--pad);max-width:calc(100vw - 24px);max-height:90dvh;overflow:auto}dialog::backdrop{background:var(--veil)}#supportLightbox{text-align:center;cursor:zoom-out}#supportLightboxImg{background:var(--qr);padding:10px;border-radius:var(--small);display:block;margin:12px auto;max-width:min(860px,100%);max-height:calc(100dvh - 210px);object-fit:contain}#mediaScrapeDialog{width:min(920px,calc(100vw - 24px))}fieldset{min-width:0;border:1px solid var(--line);border-radius:var(--small);margin:16px 0;padding:12px}legend{color:var(--muted)}.mediaCandidate{display:block;width:100%;text-align:left;margin:8px 0;overflow-wrap:anywhere}.mediaPath{overflow-wrap:anywhere;white-space:pre-wrap}#mediaQuery{flex:1;min-width:130px}#mediaYear{width:100px}.spinner{display:inline-block;width:14px;height:14px;margin-right:6px;border:2px solid var(--edge);border-top-color:currentColor;border-radius:100%;vertical-align:-2px;animation:spin .9s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}[hidden]{display:none!important}
@media(max-width:1200px){.supportGrid{grid-template-columns:repeat(2,minmax(0,1fr))}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(min-width:801px) and (max-width:1020px){:root{--rail-width:174px}.rail{padding-inline:8px}.two{grid-template-columns:1fr}main.wrap{padding-inline:18px}}
@media(max-width:800px){:root{--bar:61px}.rail{display:none}header{gap:10px;padding:0 12px}.brandRow{flex:0 1 auto;gap:7px}.brandRow h1{font-size:22px}.brandMark{width:25px;height:25px}.crumb{display:none}.languageSwitch{right:9px;gap:0}.languageSwitch button{font-size:12px;padding:5px}.menuToggle{display:grid;place-items:center;order:-1;padding:0;background:var(--raised);border-color:var(--line);color:var(--text)}#navDrawer{position:fixed;inset:0 auto 0 0;margin:0;width:min(85vw,310px);height:100dvh;max-height:100dvh;border-radius:0;border-width:0 1px 0 0;padding:18px;background:var(--rail)}body:has(#navDrawer[open]){overflow:hidden}.drawerHead{display:flex;align-items:center;justify-content:space-between;margin-bottom:16px}.drawerHead button{color:var(--text);background:var(--raised)}main.wrap{margin-left:0;padding:18px 14px 48px}.two{grid-template-columns:1fr}.hero{min-height:170px}.pageHead{margin-bottom:15px}.grid,.two,.chartGrid{gap:10px}.subtabs{gap:6px}.card{padding:16px}#cards .card{padding:14px}.chartEntry{padding:10px}}
@media(max-width:590px){.chartGrid{grid-template-columns:repeat(2,minmax(0,1fr))}.heroCopy{width:80%}.hero{padding:21px 16px}.hero p{max-width:20em;font-size:13px}.reelArt{width:24%;opacity:.55}.two{gap:12px}.card>.row{row-gap:8px}.subtabs a,.subtabs button{font-size:13px;padding:7px 9px}.downloadPane table,.downloadPane tbody,.downloadPane tr,.downloadPane td{display:block}.downloadPane thead{position:absolute;width:1px;height:1px;clip-path:inset(50%);overflow:hidden}.downloadPane tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));background:var(--field);border:1px solid var(--line);border-radius:var(--small);margin-bottom:9px;padding:12px;gap:8px}.downloadPane td{padding:0;border:0}.downloadPane td[data-caption]::before{content:attr(data-caption);display:block;font-size:11px;color:var(--muted)}.downloadPane td.name,.downloadPane td:last-child{grid-column:1/-1}.downloadPane td:last-child{padding-top:8px;border-top:1px solid var(--line)}#resources th,#resources td{padding:7px 3px}#resources td button{padding:6px}.workCard{grid-template-columns:80px minmax(0,1fr)}.hero .eyebrow,.eyebrow{font-size:10px}.num{font-size:32px}.clientName{font-size:19px}}
@media(max-width:480px){.supportGrid{grid-template-columns:1fr}.supportQrBtn{height:auto}.supportQr{height:auto;max-height:70vh}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;transition:none!important;scroll-behavior:auto!important}}
.tab[data-i18n="home"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22M3%203h7v7H3z%20M14%203h7v7h-7z%20M3%2014h7v7H3z%20M14%2014h7v7h-7z%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.tab[data-i18n="downloads"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22M12%203v12m-5-5%205%205%205-5%20M4%2015v5h16v-5%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.tab[data-i18n="codes"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22M5%203h14v18l-7-4-7%204z%20M8%208h8%20M8%2011h5%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.tab[data-i18n="actresses"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22M8%2012a4%204%200%201%200%200-8%204%204%200%200%200%200%208z%20M2%2021v-2a6%206%200%200%201%2012%200v2%20M16%205a4%204%200%200%201%200%207m1%203a5%205%200%200%201%205%205%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.tab[data-i18n="wanted"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22M12%2021%204%2013C-2%205%207%200%2012%207c5-7%2014-2%208%206z%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.tab[data-i18n="rated"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22m12%202%203%206.5%207%201-5%205%201%207-6-3.5L6%2021l1-6.5-5-5%207-1z%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.tab[data-i18n="contactSponsor"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22M3%204h18v13H9l-5%204v-4H3z%20M7%209h10m-10%204h6%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.tab[data-i18n="settings"]{--icon:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%3E%3Cpath%20d%3D%22M4%206h5m5%200h6M4%2012h10m5%200h1M4%2018h2m5%200h9%20M9%203v6m5%200v6M6%2015v6%22%20fill%3D%22none%22%20stroke%3D%22black%22%20stroke-width%3D%221.6%22%20stroke-linejoin%3D%22round%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E")}
.pickItem{display:inline-flex;align-items:center;border:0;background:transparent;color:var(--text);font-size:15px;padding:0;min-height:44px;text-align:left}.pickItem[aria-pressed="true"]{color:var(--brand)}.codeItem{padding-block:4px 8px}.codeItem .muted:empty{display:none}.codeItem .muted:not(:empty){padding-bottom:4px}.workCard a{display:inline-flex;align-items:center;min-height:44px}.railFoot{user-select:none}
.fieldGroup{display:flex;flex-direction:column;gap:4px;align-items:stretch;min-width:0}.fieldGroup>label{font-size:12px;color:var(--muted);font-weight:600}.row:has(>.fieldGroup){align-items:flex-end}.fieldGroup .wideInput{width:clamp(180px,22vw,350px)}.textEn,html:lang(en) .textZh{display:none}html:lang(en) .textEn{display:inline}
.activityPanel h2{display:flex;align-items:center;gap:10px}.activityPanel h2::before{content:"";width:17px;height:14px;border-block:2px solid var(--gold-edge);background:linear-gradient(var(--brand),var(--brand)) left center/70% 2px no-repeat}#mediaPreview:not(:empty){border-top:1px solid var(--line);padding:15px 0 0}#mediaPreview h3{margin-bottom:8px}
.flag{width:18px;height:12px;flex:none;border-radius:2px;overflow:hidden}.languageSwitch button{display:inline-flex;align-items:center;gap:5px}.chartEntry .row>button{background:var(--gold-bg);border-color:var(--gold-edge);color:var(--brand);padding:7px 9px;font-size:13px}.chartEntry strong{display:flex;align-items:baseline;gap:8px;color:var(--muted);margin:4px 0 8px}.rankMark{font:500 25px/1 var(--serif);letter-spacing:-.05em;color:var(--brand)}.chartGrid>.emptyState{grid-column:1/-1}.transferMeter{width:100%;height:4px;display:block;margin-top:6px;accent-color:var(--brand);border:0;background:var(--line)}.transferMeter::-webkit-progress-bar{background:var(--line)}.transferMeter::-webkit-progress-value{background:var(--brand)}
@media(max-width:400px){.brandRow h1{font-size:20px}.brandRow{gap:5px}.flag{width:16px}.languageSwitch button{gap:3px;padding:5px 3px}}
</style></head>
<body><header><a class="skip" href="#archiveMain" data-i18n="skipContent">跳至内容</a><div class="brandRow"><div class="languageSwitch" role="group" aria-label="界面语言 / Interface language">
<button type="button" lang="zh-CN" data-ui-lang="zh" aria-pressed="true" onclick="setHeaderLanguage('zh')"><svg aria-hidden="true" viewBox="0 0 28 18" class="flag"><rect width="28" height="18" rx="2" fill="var(--flag-red)"/><g fill="var(--flag-yellow)"><path d="m6 2 1.1 3.1h3.1L7.7 7l.9 3L6 8.1 3.4 10l.9-3-2.5-1.9h3.1z"/><circle cx="11" cy="2.5" r=".8"/><circle cx="13" cy="4.5" r=".8"/><circle cx="13" cy="7" r=".8"/><circle cx="11" cy="9" r=".8"/></g></svg> 中文</button>
<button type="button" lang="en" data-ui-lang="en" aria-pressed="false" onclick="setHeaderLanguage('en')"><svg aria-hidden="true" viewBox="0 0 28 18" class="flag"><rect width="28" height="18" rx="2" fill="var(--flag-blue)"/><path d="m0 0 28 18m0-18L0 18" stroke="var(--qr)" stroke-width="4"/><path d="m0 0 28 18m0-18L0 18" stroke="var(--flag-red)" stroke-width="1.4"/><path d="M14 0v18M0 9h28" stroke="var(--qr)" stroke-width="6"/><path d="M14 0v18M0 9h28" stroke="var(--flag-red)" stroke-width="3.5"/></svg> English</button>
</div><svg class="brandMark" aria-hidden="true" viewBox="0 0 36 36"><rect x="1" y="2" width="34" height="32" rx="5" fill="currentColor"/><g fill="var(--ink)"><path d="M10 11h16v14H10z"/><rect x="4" y="7" width="3" height="3" rx=".6"/><rect x="4" y="13" width="3" height="3" rx=".6"/><rect x="4" y="19" width="3" height="3" rx=".6"/><rect x="4" y="25" width="3" height="3" rx=".6"/><rect x="29" y="7" width="3" height="3" rx=".6"/><rect x="29" y="13" width="3" height="3" rx=".6"/><rect x="29" y="19" width="3" height="3" rx=".6"/><rect x="29" y="25" width="3" height="3" rx=".6"/></g><path d="m16 14 6 4-6 4z" fill="currentColor"/></svg><h1>JavMaster</h1></div>
<div class="crumb"><span data-i18n="archiveLabel">影片档案</span><i aria-hidden="true">/</i><b id="archiveCrumb" data-i18n="home">主页</b></div><span role="status" id="languageStatus"></span>
<button type="button" class="menuToggle" id="navToggle" aria-haspopup="dialog" aria-controls="navDrawer" aria-expanded="false" aria-label="导航 / Navigation" onclick="openArchiveNav()"><svg aria-hidden="true" width="18" height="18" viewBox="0 0 20 20" stroke="currentColor" fill="none" stroke-width="1.6"><path d="M2 5h16M2 10h16M2 15h12"/></svg></button></header>
<aside class="rail"><div class="railLabel" data-i18n="navLabel">工作区</div><div id="railSlot"><nav id="archiveNav" class="tabs" aria-label="主导航 / Main navigation"><button class="tab active" aria-current="page" onclick="showTab('home')" data-i18n="home">主页</button><button class="tab" onclick="showTab('downloads')" data-i18n="downloads">下载</button><button class="tab" onclick="showTab('codes')" data-i18n="codes">番号</button><button class="tab" onclick="showTab('actresses')" data-i18n="actresses">女优</button><!--wanted-tab--><button class="tab" onclick="showTab('support')" data-i18n="contactSponsor">联系作者/打赏</button><button class="tab" onclick="showTab('settings')" data-i18n="settings">设置</button></nav></div><div class="railFoot" aria-hidden="true"><span class="perfs"></span>JAVMASTER</div></aside>
<dialog id="navDrawer" aria-labelledby="drawerTitle" onclose="restoreArchiveNav()" onclick="if(event.target===this && event.clientX>=this.getBoundingClientRect().right)this.close()"><div class="drawerHead"><b id="drawerTitle" data-i18n="navLabel">工作区</b><button type="button" onclick="this.closest('dialog').close()" data-i18n="mediaClose">关闭</button></div></dialog>
<main class="wrap" id="archiveMain" tabindex="-1"><div class="canvas">
<section id="home" class="page active"><div class="hero"><div class="heroCopy"><div class="eyebrow" data-i18n="archiveDesk">影片档案工作台</div><h2 data-i18n="overview">馆藏总览</h2><p data-i18n="overviewIntro">查看下载器状态、追踪列表和最新资源动态。</p></div><svg class="reelArt" viewBox="0 0 320 195" preserveAspectRatio="xMidYMid slice" fill="none" aria-hidden="true"><defs><pattern id="etch" width="9" height="9" patternUnits="userSpaceOnUse"><path d="M0 9 9 0" stroke="currentColor" opacity=".1" stroke-width=".6"/></pattern></defs><rect width="320" height="195" fill="url(#etch)"/><g stroke="currentColor" opacity=".5"><path d="M12 20h14m-7-7v14M285 174h14m-7-7v14"/><g transform="translate(173 103) rotate(-17)"><circle r="92"/><circle r="87" stroke-width="3"/><circle r="80"/><circle r="73" stroke-dasharray="1 5"/><circle r="17"/><circle r="8"/><g transform="rotate(0)"><path d="M-13-24C-27-33-32-54-18-63c13-10 37-7 41 6 4 12-10 29-23 34-5 2-9 1-13-1Z"/><path d="M-20-45c-3-10 1-17 9-19"/></g><g transform="rotate(72)"><path d="M-13-24C-27-33-32-54-18-63c13-10 37-7 41 6 4 12-10 29-23 34-5 2-9 1-13-1Z"/><path d="M-20-45c-3-10 1-17 9-19"/></g><g transform="rotate(144)"><path d="M-13-24C-27-33-32-54-18-63c13-10 37-7 41 6 4 12-10 29-23 34-5 2-9 1-13-1Z"/><path d="M-20-45c-3-10 1-17 9-19"/></g><g transform="rotate(216)"><path d="M-13-24C-27-33-32-54-18-63c13-10 37-7 41 6 4 12-10 29-23 34-5 2-9 1-13-1Z"/><path d="M-20-45c-3-10 1-17 9-19"/></g><g transform="rotate(288)"><path d="M-13-24C-27-33-32-54-18-63c13-10 37-7 41 6 4 12-10 29-23 34-5 2-9 1-13-1Z"/><path d="M-20-45c-3-10 1-17 9-19"/></g></g></g><g transform="translate(10 135) rotate(15)" stroke="currentColor"><rect width="306" height="24" fill="var(--gold-bg)"/><path d="M0 4h306M0 20h306" stroke-dasharray="5 4" stroke-width="2"/><path d="M0 7h306M0 17h306" opacity=".45"/><path d="M20 7v10m25-10v10m25-10v10m25-10v10m25-10v10m25-10v10m25-10v10m25-10v10m25-10v10m25-10v10m25-10v10" opacity=".6"/></g></svg></div><div class="grid" id="cards"></div><div class="section card activityPanel"><h2 data-i18n="updates">资源更新提示</h2><div id="updates"></div></div></section>
<section id="wanted" class="page"><div class="pageHead"><div class="eyebrow" data-i18n="charts">JavLibrary 榜单</div><h2 data-i18n="wanted">最想要</h2><p class="pageNote" data-i18n="chartIntro">浏览 JavLibrary 榜单，查看收录状态。</p></div><div class="card"><div class="row"><h2>JavLibrary · <span data-i18n="wanted">最想要</span></h2><button class="secondary" id="wantedRefresh" onclick="loadWanted(true)" data-i18n="wantedRefresh">同步榜单</button></div><p data-display-hint><button type="button" class="secondary" onclick="openDisplaySettings()" data-i18n="webTitleShortcut">网页标题翻译已关闭 · 打开设置</button></p><p id="wantedStatus" class="muted" aria-live="polite"></p><div id="wantedList" class="chartGrid"></div></div></section>
<section id="rated" class="page"><div class="pageHead"><div class="eyebrow" data-i18n="charts">JavLibrary 榜单</div><h2 data-i18n="rated">高评价</h2><p class="pageNote" data-i18n="chartIntro">浏览 JavLibrary 榜单，查看收录状态。</p></div><div class="card"><div class="row"><h2>JavLibrary · <span data-i18n="rated">高评价</span></h2><button class="secondary" id="ratedRefresh" onclick="loadWanted(true,'rated')" data-i18n="wantedRefresh">同步榜单</button></div><p data-display-hint><button type="button" class="secondary" onclick="openDisplaySettings()" data-i18n="webTitleShortcut">网页标题翻译已关闭 · 打开设置</button></p><p id="ratedStatus" class="muted" aria-live="polite"></p><div id="ratedList" class="chartGrid"></div></div></section>
<section id="support" class="page"><div class="pageHead"><div class="eyebrow" data-i18n="systemLabel">系统</div><h2 data-i18n="contactSponsor">联系作者/打赏</h2></div><div class="card supportIntroCard"><p class="muted" data-i18n="supportIntro">欢迎通过 Telegram 联系作者；如果 JavMaster 对你有帮助，也欢迎随缘打赏支持项目继续维护。</p><h3 data-i18n="sponsorRequest">求赞助</h3><p data-i18n="sponsorText1">这个项目为本人使用 AI 制作，token 消耗巨大，请求路过的大哥大姐行行好。</p><p class="muted" data-i18n="sponsorText2">如果 JavMaster 对你有帮助，欢迎随缘赞助。收款码中的个人头像 / ID 信息已做遮挡处理；Telegram 卡片展示的是作者的联系账号 @FOW_T。</p><p class="muted" data-i18n="supportScanHint">点击二维码可放大，方便用另一台设备扫码；在手机上可直接点下方按钮打开对应 App。</p><span id="supportZoomLabel" class="srOnly" data-i18n="enlargeQr">放大二维码</span></div><div class="supportGrid section"><article class="supportBox"><h3 id="supportTelegramTitle" data-i18n="telegramContact">Telegram 联系方式</h3><button type="button" class="supportQrBtn" aria-haspopup="dialog" aria-labelledby="supportZoomLabel supportTelegramTitle" onclick="openSupportQr(this)"><img class="supportQr" src="/assets/tele.png" alt="Telegram @FOW_T"></button><div class="supportActions"><a id="supportTelegramLink" class="supportLink" href="https://t.me/FOW_T" target="_blank" rel="noopener noreferrer" data-i18n="openTelegram">打开 Telegram</a></div></article><article class="supportBox"><h3 id="supportWechatTitle" data-i18n="wechatSponsor">微信赞助</h3><button type="button" class="supportQrBtn" aria-haspopup="dialog" aria-labelledby="supportZoomLabel supportWechatTitle" onclick="openSupportQr(this)"><img class="supportQr" src="/assets/sponsor/sponsor-wechat.png" alt="WeChat Pay QR"></button><div class="supportActions"><p class="supportHint" data-i18n="wechatHint">请用另一台设备扫码，或在微信中长按识别</p></div></article><article class="supportBox"><h3 id="supportAlipayTitle" data-i18n="alipaySponsor">支付宝赞助</h3><button type="button" class="supportQrBtn" aria-haspopup="dialog" aria-labelledby="supportZoomLabel supportAlipayTitle" onclick="openSupportQr(this)"><img class="supportQr" src="/assets/sponsor/sponsor-alipay.png" alt="Alipay QR"></button><div class="supportActions"><a id="supportAlipayLink" class="supportLink" href="https://qr.alipay.com/tsx12924ku3uecvqg7nxp35" target="_blank" rel="noopener noreferrer" data-i18n="openAlipay">手机打开支付宝</a></div></article><article class="supportBox"><h3 id="supportPaypalTitle" data-i18n="paypalSponsor">PayPal Tip Jar</h3><button type="button" class="supportQrBtn" aria-haspopup="dialog" aria-labelledby="supportZoomLabel supportPaypalTitle" onclick="openSupportQr(this)"><img class="supportQr" src="/assets/sponsor/sponsor-paypal.png" alt="PayPal tip jar QR"></button><div class="supportActions"><a id="supportPaypalLink" class="supportLink" href="https://www.paypal.com/qrcodes/managed/f1384a5e-3552-4acd-9922-9b5a6a9d07f7" target="_blank" rel="noopener noreferrer" data-i18n="openPaypal">打开 PayPal</a></div></article></div></section>
<section id="downloads" class="page"><div class="pageHead"><div class="eyebrow" data-i18n="operations">工作台</div><h2 data-i18n="downloads">下载</h2><p class="pageNote" data-i18n="transfersIntro">管理正在下载的任务，整理已完成的影片。</p></div><div class="card"><div class="row" style="justify-content:space-between"><div class="subtabs"><button id="downloadsRunningTab" class="subtab active" onclick="showDownloadsPage('running')" data-i18n="downloading">正在下载</button><button id="downloadsDoneTab" class="subtab" onclick="showDownloadsPage('done')" data-i18n="completedDownloads">下载完成</button><a id="openDownloaderBtn" class="subtab" role="button" style="text-decoration:none" href="/api/downloader/open" target="_blank" rel="noopener noreferrer" data-i18n="openDownloader">打开下载器</a></div><div class="row"><button id="scrapeAllDoneBtn" class="secondary" style="display:none" onclick="scrapeAllDoneTasks()" data-i18n="scrapeAll">刮削全部 JAV</button><button id="clearDoneBtn" class="danger" style="display:none" onclick="clearDoneTasks()" data-i18n="clearCompletedDownloads">清空下载完成列表</button></div></div><div id="downloadsRunningPane" class="downloadPane"><div id="running"></div></div><div id="downloadsDonePane" class="downloadPane" style="display:none"><div class="row" style="margin:12px 0"><label class="muted" for="doneScrapeOutputPath" data-i18n="scrapeTarget">刮削目标</label><input id="doneScrapeOutputPath" class="wideInput" value="/downloads/JAV_Sorted"><span id="scrapeStatus" class="muted"></span></div><div id="done"></div></div></div></section>
<section id="codes" class="page"><div class="pageHead"><div class="eyebrow" data-i18n="collection">追踪馆藏</div><h2 data-i18n="codeWatchlist">番号列表</h2><p class="pageNote" data-i18n="codesIntro">从列表选择番号，查看和筛选对应资源。</p></div><div class="two"><div class="card"><h2 data-i18n="codeWatchlist">番号列表</h2><div class="row"><label class="srOnly" for="codesInput" data-i18n="codeEntry">添加番号</label><input id="codesInput" data-placeholder="codeEntry" placeholder="添加番号"><button id="addCodesBtn" onclick="addCodes()" data-i18n="add">添加</button></div><button id="refreshCodesBtn" class="secondary" style="margin-top:10px" onclick="refreshCodes()" data-i18n="searchAll">搜索全部</button><div id="codeStatus" class="statusLine muted"></div><div id="codeList" style="margin-top:12px"></div></div><div class="card"><h2><span id="selectedCode">-</span> <span data-i18n="resources">资源</span></h2><div class="row"><div class="fieldGroup"><label for="minGb" data-i18n="minSize">最小 GB</label><input id="minGb" type="number" step="0.1" data-placeholder="minSize" placeholder="最小 GB"></div><div class="fieldGroup"><label for="maxGb" data-i18n="maxSize">最大 GB</label><input id="maxGb" type="number" step="0.1" data-placeholder="maxSize" placeholder="最大 GB"></div><div class="fieldGroup"><label for="kw" data-i18n="keywordFilter">关键词</label><input id="kw" data-placeholder="keywordFilter" placeholder="关键词"></div><button onclick="loadResources()" data-i18n="filter">筛选</button></div><div id="resources" style="margin-top:12px"></div></div></div></section>
<section id="actresses" class="page"><div class="pageHead"><div class="eyebrow" data-i18n="collection">追踪馆藏</div><h2 data-i18n="actressWatchlist">女优列表</h2><p class="pageNote" data-i18n="actressIntro">从列表选择女优，查看作品和更新。</p></div><div class="two"><div class="card"><div class="row" style="justify-content:space-between"><h2 data-i18n="actressWatchlist">女优列表</h2><button id="refreshActressesBtn" class="secondary" onclick="refreshActresses()" data-i18n="refreshWorks">更新作品</button></div><div class="row"><label class="srOnly" for="actressInput" data-i18n="actressEntry">添加女优</label><input id="actressInput" data-placeholder="actressEntry" placeholder="添加女优"><button onclick="addActress()" data-i18n="add">添加</button></div><div id="actressStatus" class="statusLine muted"></div><div id="actressList" style="margin-top:12px"></div></div><div class="card"><h2><span id="selectedActress">-</span> <span data-i18n="works">作品</span></h2><div class="row"><div class="fieldGroup"><label for="since" data-i18n="rangeFrom">起始日期</label><input id="since" type="date"></div><div class="fieldGroup"><label for="workCount" data-i18n="workLimit">作品数量</label><input id="workCount" type="number" min="1" max="50" value="5"></div><button onclick="loadWorks()" data-i18n="filter">筛选</button><button id="refreshWorksBtn" class="secondary" onclick="refreshSelectedWorks()" data-i18n="refreshSelectedWorks">重新抓取</button></div><p data-display-hint><button type="button" class="secondary" onclick="openDisplaySettings()" data-i18n="webTitleShortcut">网页标题翻译已关闭 · 打开设置</button></p><div id="works" style="margin-top:12px"></div></div></div></section>
<section id="settings" class="page"><div class="pageHead"><div class="eyebrow" data-i18n="systemLabel">系统</div><h2 data-i18n="settings">设置</h2><p class="pageNote" data-i18n="settingsIntro">配置下载器、定时更新和媒体整理。</p></div><div class="card"><h2 data-i18n="generalSettings">界面偏好</h2><div class="row"><label for="language" data-i18n="language">语言</label><select id="language"><option value="zh">中文</option><option value="en">English</option></select></div><hr><h3>Discord Bot</h3><div class="row"><label><input id="discordEnabled" type="checkbox"> Discord Bot</label><div class="fieldGroup"><label for="botToken" data-i18n="botTokenLabel">Bot Token</label><input id="botToken" class="wideInput" type="password" data-placeholder="botTokenLabel" placeholder="Bot Token"></div></div><hr><h3 data-i18n="sCode">自动搜索番号</h3><div class="row"><label><input id="codeSearchEnabled" type="checkbox"> <span data-i18n="onCode">启用自动搜索番号</span></label><div class="fieldGroup"><label for="codeSearchMode" data-i18n="scheduleMode">运行方式</label><select id="codeSearchMode" onchange="updateScheduleVisibility()"><option value="interval" data-i18n="every">间隔运行</option><option value="daily" data-i18n="daily">每天定时</option></select></div><span id="codeIntervalGroup" class="row" style="display:inline-flex"><label class="srOnly" for="codeIntervalHours" data-i18n="hours">小时</label><input id="codeIntervalHours" type="number" min="1" step="1" value="6"><span class="muted" data-i18n="hours">小时</span></span><span id="codeDailyGroup" class="row" style="display:none"><span class="muted" data-i18n="runTime">每天运行时间</span><label class="srOnly" for="codeDailyTime" data-i18n="runTime">每天运行时间</label><input id="codeDailyTime" type="time" value="09:00"></span></div><hr><h3 data-i18n="sActor">自动更新女优作品</h3><div class="row"><label><input id="actressSearchEnabled" type="checkbox"> <span data-i18n="onActor">启用自动更新女优作品</span></label><div class="fieldGroup"><label for="actressSearchMode" data-i18n="scheduleMode">运行方式</label><select id="actressSearchMode" onchange="updateScheduleVisibility()"><option value="interval" data-i18n="every">间隔运行</option><option value="daily" data-i18n="daily">每天定时</option></select></div><span id="actressIntervalGroup" class="row" style="display:inline-flex"><label class="srOnly" for="actressIntervalHours" data-i18n="hours">小时</label><input id="actressIntervalHours" type="number" min="1" step="1" value="12"><span class="muted" data-i18n="hours">小时</span></span><span id="actressDailyGroup" class="row" style="display:none"><span class="muted" data-i18n="runTime">每天运行时间</span><label class="srOnly" for="actressDailyTime" data-i18n="runTime">每天运行时间</label><input id="actressDailyTime" type="time" value="09:30"></span></div><hr><h3 data-i18n="clientSetup">下载器连接</h3><div class="row"><label for="downloadClient" data-i18n="downloader">下载器</label><select id="downloadClient"><option value="gopeed">Gopeed</option><option value="qbittorrent">qBittorrent</option><option value="aria2">Aria2</option></select><span class="muted" data-i18n="clientNote">推送资源和下载列表会使用当前选择的下载器</span></div><div id="gopeedSettingsPanel" class="card section"><h3 data-i18n="gopeedConnection">Gopeed 连接</h3><div class="row"><div class="fieldGroup"><label for="gopeedUrl" data-i18n="gopeedUrlLabel">Gopeed API URL</label><input id="gopeedUrl" class="wideInput" data-placeholder="gopeedUrlLabel" placeholder="Gopeed API URL"></div><div class="fieldGroup"><label for="gopeedUsername" data-i18n="userOptional">用户名（可选）</label><input id="gopeedUsername" data-placeholder="userOptional" placeholder="用户名（可选）"></div><div class="fieldGroup"><label for="gopeedToken" data-i18n="gopeedTokenLabel">Gopeed API Token</label><input id="gopeedToken" type="password" data-placeholder="keepSecret" placeholder="留空保持不变"></div><button class="secondary" onclick="testGopeed()" data-i18n="gopeedTest">测试 Gopeed</button></div><div class="row"><label for="gopeedWebuiUrl" data-i18n="webuiUrl">网页端地址</label><input id="gopeedWebuiUrl" type="url" class="wideInput" placeholder="https://..."><span class="muted" data-i18n="webuiOptional">可选；留空使用连接地址，外网访问可填写反代地址</span></div><div class="row"><div class="fieldGroup"><label for="gopeedDownloadPath" data-i18n="downloadPath">下载目录</label><input id="gopeedDownloadPath" class="wideInput" data-placeholder="downloadPath" placeholder="下载目录"></div><span class="muted" data-i18n="gopeedPath">Gopeed 容器内路径</span></div><div class="muted" id="gopeedTokenHint"></div><div class="statusLine muted" id="gopeedTestStatus"></div></div><div id="qbittorrentSettingsPanel" class="card section"><h3 data-i18n="qbittorrentConnection">qBittorrent 连接</h3><div class="row"><div class="fieldGroup"><label for="qbittorrentUrl" data-i18n="qbittorrentUrlLabel">qBittorrent WebUI URL</label><input id="qbittorrentUrl" class="wideInput" data-placeholder="qbittorrentUrlLabel" placeholder="qBittorrent WebUI URL"></div><div class="fieldGroup"><label for="qbittorrentUsername" data-i18n="userName">用户名</label><input id="qbittorrentUsername" data-placeholder="userName" placeholder="用户名"></div><div class="fieldGroup"><label for="qbittorrentPassword" data-i18n="pwLabel">密码</label><input id="qbittorrentPassword" type="password" data-placeholder="keepSecret" placeholder="留空保持不变"></div><button class="secondary" onclick="testQbittorrent()" data-i18n="qbittorrentTest">测试 qBittorrent</button></div><div class="row"><label for="qbittorrentWebuiUrl" data-i18n="webuiUrl">网页端地址</label><input id="qbittorrentWebuiUrl" type="url" class="wideInput" placeholder="https://..."><span class="muted" data-i18n="webuiOptional">可选；留空使用连接地址，外网访问可填写反代地址</span></div><div class="row"><div class="fieldGroup"><label for="qbittorrentDownloadPath" data-i18n="downloadPath">下载目录</label><input id="qbittorrentDownloadPath" class="wideInput" data-placeholder="downloadPath" placeholder="下载目录"></div><span class="muted" data-i18n="qbPath">qBittorrent 容器内路径</span></div><div class="muted" id="qbittorrentPasswordHint"></div><div class="statusLine muted" id="qbittorrentTestStatus"></div></div><div id="aria2SettingsPanel" class="card section"><h3 data-i18n="aria2Connection">Aria2 连接</h3><div class="row"><div class="fieldGroup"><label for="aria2Url" data-i18n="aria2UrlLabel">Aria2 JSON-RPC URL</label><input id="aria2Url" class="wideInput" data-placeholder="aria2UrlLabel" placeholder="Aria2 JSON-RPC URL"></div><div class="fieldGroup"><label for="aria2Secret" data-i18n="aria2SecretLabel">Aria2 RPC Secret</label><input id="aria2Secret" type="password" data-placeholder="keepSecret" placeholder="留空保持不变"></div><button class="secondary" onclick="testAria2()" data-i18n="aria2Test">测试 Aria2</button></div><div class="row"><label for="aria2WebuiUrl" data-i18n="webuiUrl">网页端地址</label><input id="aria2WebuiUrl" type="url" class="wideInput" placeholder="https://..."><span class="muted" data-i18n="webuiAria2">填写 AriaNg 等网页端地址，不能填写 JSON-RPC 地址</span></div><div class="row"><div class="fieldGroup"><label for="aria2DownloadPath" data-i18n="downloadPath">下载目录</label><input id="aria2DownloadPath" class="wideInput" data-placeholder="downloadPath" placeholder="下载目录"></div><span class="muted" data-i18n="ariaPath">Aria2 容器/主机路径</span></div><div class="muted" id="aria2SecretHint"></div><div class="statusLine muted" id="aria2TestStatus"></div></div><hr><h3 data-i18n="jellyfinConnection">Jellyfin 连接</h3><div class="row"><label><input id="jellyfinEnabled" type="checkbox"> <span data-i18n="enableJellyfin">启用 Jellyfin 库检查</span></label><div class="fieldGroup"><label for="jellyfinUrl" data-i18n="jellyfinUrlLabel">Jellyfin URL</label><input id="jellyfinUrl" class="wideInput" data-placeholder="jellyfinUrlLabel" placeholder="Jellyfin URL"></div><div class="fieldGroup"><label for="jellyfinApiKey" data-i18n="jellyfinApiKeyLabel">Jellyfin API Key</label><input id="jellyfinApiKey" type="password" data-placeholder="keepSecret" placeholder="留空保持不变"></div><button class="secondary" onclick="testJellyfin()" data-i18n="jellyfinTest">测试 Jellyfin</button></div><div class="muted" id="jellyfinApiKeyHint"></div><div class="statusLine muted" id="jellyfinTestStatus"></div><hr><h3 data-i18n="normalMediaSettings">普通影视刮削</h3><div class="row"><label for="showsOutputPath" data-i18n="showsOutputPath">剧集输出目录</label><input id="showsOutputPath" value="/shows" class="wideInput"><label for="moviesOutputPath" data-i18n="moviesOutputPath">电影输出目录</label><input id="moviesOutputPath" value="/movies" class="wideInput"></div><p class="muted" data-i18n="normalMediaSettingsNote">同一剧集的多集文件归入同一剧集目录；校验成功后移动源文件，只保留整理后的一份。</p><hr><h3 data-i18n="webTitleSettings">网页标题翻译</h3>
<div class="row"><label for="webTitleTranslationTarget" data-i18n="webTitleTranslationTarget">自动翻译网页标题为</label><select id="webTitleTranslationTarget" aria-describedby="titleTranslationDetails">
<option value="" data-i18n="translationOff">关闭（保留原题）</option><option value="zh" data-i18n="translationZh">简体中文</option><option value="en" data-i18n="translationEn">英语</option><option value="ja" data-i18n="translationJa">日语</option></select></div>
<div class="row"><label for="titleTranslationProvider" data-i18n="providerLabel">网页与 NFO 共用的翻译服务</label><select id="titleTranslationProvider" aria-describedby="titleTranslationDetails">
<option value="google_v1" data-i18n="provider_google_v1">Google V1（默认，非官方）</option>
<option value="mymemory" data-i18n="provider_mymemory">MyMemory（匿名）</option>
<option value="deepl" data-i18n="provider_deepl">DeepL API</option>
<option value="google_cloud" data-i18n="provider_google_cloud">Google Cloud Translation</option>
<option value="azure" data-i18n="provider_azure">Azure Translator</option>
<option value="local" data-i18n="provider_local">本地服务（可选，须已安装）</option>
</select></div>
<div id="titleTranslationDetails"><p class="muted" id="titleTranslationHint" data-i18n="titleTranslationHint">默认关闭。保存网页目标后，仅将当前可见的日文作品原题发送给所选翻译服务；网页目标为日语时保留原题。NFO 目标仅用于新刮削。选择在线服务即同意向该第三方分享标题。失败时保留原题，不会改用其他服务或付费接口。界面语言独立设置。</p>
<div id="providerPanel_google_v1"><p data-i18n="help_google_v1">采用 LLPlayer 风格的非官方 Google 接口：无需注册或密钥，无服务保障（SLA），接口可能限流或失效。</p>
</div>
<div id="providerPanel_mymemory" hidden><p data-i18n="help_mymemory">匿名访问 MyMemory，无需注册或密钥；有每日限额。</p>
<p><a href="https://mymemory.translated.net/doc/usagelimits.php" target="_blank" rel="noopener noreferrer" data-i18n="link_limits">匿名额度</a></p>
</div>
<div id="providerPanel_deepl" hidden><p data-i18n="help_deepl">需要 DeepL API 密钥。新 API Developer 方案免费额度为累计 100 万字符，不重置。旧 API Free 每月 50 万字符，不再接受新注册。</p>
<p><a href="https://www.deepl.com/en/signup?cta=checkout&amp;is_api=true&amp;productId=api-developer" target="_blank" rel="noopener noreferrer" data-i18n="link_deepl">注册 DeepL API Developer</a> · <a href="https://support.deepl.com/hc/en-us/articles/360021200939-DeepL-API-plans" target="_blank" rel="noopener noreferrer" data-i18n="link_plans">方案与额度</a></p>
<label for="deepl_api_key" data-i18n="keyLabel">API 密钥</label> <input type="password" id="deepl_api_key" autocomplete="new-password" spellcheck="false" aria-describedby="deepl_api_key_hint"> <small id="deepl_api_key_hint" role="status" data-i18n="keyMissing">尚未保存密钥。</small>
</div>
<div id="providerPanel_google_cloud" hidden><p data-i18n="help_google_cloud">需要单独的 Google Cloud API 密钥。先为项目启用结算和 Cloud Translation API；可能产生费用。与无需密钥的 Google V1 不同。</p>
<p><a href="https://cloud.google.com/free" target="_blank" rel="noopener noreferrer" data-i18n="link_cloud">注册 Google Cloud</a> · <a href="https://docs.cloud.google.com/translate/docs/setup" target="_blank" rel="noopener noreferrer" data-i18n="link_setup">启用翻译 API</a></p>
<label for="google_translate_api_key" data-i18n="keyLabel">API 密钥</label> <input type="password" id="google_translate_api_key" autocomplete="new-password" spellcheck="false" aria-describedby="google_translate_api_key_hint"> <small id="google_translate_api_key_hint" role="status" data-i18n="keyMissing">尚未保存密钥。</small>
</div>
<div id="providerPanel_azure" hidden><p data-i18n="help_azure">需要单独的 Azure Translator 资源密钥。区域资源还需填写与资源匹配的区域；费用取决于定价层级。</p>
<p><a href="https://azure.microsoft.com/en-us/free/" target="_blank" rel="noopener noreferrer" data-i18n="link_azure">注册 Azure</a> · <a href="https://learn.microsoft.com/en-us/azure/ai-services/translator/how-to/create-translator-resource" target="_blank" rel="noopener noreferrer" data-i18n="link_resource">创建 Translator 资源</a></p>
<label for="azure_translate_key" data-i18n="keyLabel">API 密钥</label> <input type="password" id="azure_translate_key" autocomplete="new-password" spellcheck="false" aria-describedby="azure_translate_key_hint"> <small id="azure_translate_key_hint" role="status" data-i18n="keyMissing">尚未保存密钥。</small>
<label for="azure_translate_region" data-i18n="azureRegion">Azure 资源区域</label> <input id="azure_translate_region" placeholder="eastus" spellcheck="false">
</div>
<div id="providerPanel_local" hidden><p data-i18n="help_local">仅使用已有翻译服务，不会安装引擎或模型。只有服务确实运行在本机时才是离线翻译。日译中可能经英语中转而误译。</p>
<p id="titleTranslationWarning" class="warn" role="status" data-i18n="titleTranslationWarning">未配置本地服务地址（JAVMASTER_TRANSLATE_URL）；将使用原题。</p>
</div>
</div>
<hr><h3 data-i18n="javScrapeSettings">JAV 刮削设置</h3>
<div class="row"><label for="titleTranslationTarget" data-i18n="titleTranslationTarget">新刮削的 NFO 标题语言</label><select id="titleTranslationTarget" aria-describedby="titleTranslationDetails">
<option value="" data-i18n="translationOff">关闭（保留原题）</option><option value="zh" data-i18n="translationZh">简体中文</option><option value="en" data-i18n="translationEn">英语</option><option value="ja" data-i18n="translationJa">日语</option></select></div>
<div class="row"><label for="scrapeOutputPath" data-i18n="javOutputDir">JAV 输出目录</label><input id="scrapeOutputPath" class="wideInput" placeholder="/downloads/JAV_Sorted"><label><input id="scrapeRemoveTaskAfterSuccess" type="checkbox"> <span data-i18n="removeScrapedTask">刮削成功后移除已完成的下载任务（不删除媒体）</span></label></div><hr><div class="row"><label><input id="previewImages" type="checkbox"> <span data-i18n="previewImages">女优作品显示预览图片</span></label><label><input id="autoRemoveCodeAfterPush" type="checkbox"> <span data-i18n="autoRemoveCodeAfterPush">番号推送完成后自动从番号列表删除</span></label><label><input id="downloadCompletionNotifyEnabled" type="checkbox"> <span data-i18n="downloadCompletionNotifyEnabled">下载完成后 Discord 播报</span></label></div><button id="settingsSave" onclick="saveSettingsForm()" data-i18n="save">保存</button><p class="muted" data-i18n="restartNote">Discord Token / Bot 开关需要重启容器后生效。</p></div><div class="section card"><h2 data-i18n="changePassword">修改网页登录密码</h2><div class="row"><div class="fieldGroup"><label for="currentPassword" data-i18n="currentPw">当前密码</label><input id="currentPassword" type="password" data-placeholder="currentPw" placeholder="当前密码"></div><div class="fieldGroup"><label for="newPassword" data-i18n="newPw">新密码，至少 6 位</label><input id="newPassword" type="password" data-placeholder="newPw" placeholder="新密码，至少 6 位"></div><button onclick="changePassword()" data-i18n="changePassword">修改密码</button></div><p class="muted" data-i18n="passwordNote">默认账号 admin，默认密码 123456。修改后请用新密码重新登录。</p></div><div class="section card"><h2 data-i18n="maintenance">维护</h2><button onclick="manualCheck()" data-i18n="testCheck">检查</button> <button onclick="refreshActresses()" data-i18n="refreshWorks">更新作品</button> <button onclick="logout()" data-i18n="logout">退出登录</button> <button class="danger" onclick="cleanJunk()" data-i18n="clean">清理垃圾文件</button><pre id="log">Ready.</pre></div></section>
</div></main>
<dialog id="mediaScrapeDialog" aria-labelledby="mediaScrapeHeading">
  <div class="row" style="justify-content:space-between"><h2 id="mediaScrapeHeading" data-i18n="mediaScrape">影视刮削</h2><button type="button" class="secondary" onclick="closeMediaScrape()" data-i18n="mediaClose">关闭</button></div>
  <p class="muted" data-i18n="mediaPreserveNote">成功校验后移动影片和字幕，只保留目标目录中的一份；原下载路径不能继续做种。关闭窗口不会取消后台任务。</p>
  <form onsubmit="event.preventDefault();searchMediaScrape()">
    <div class="row"><label for="mediaKind" data-i18n="mediaKind">类型</label><select id="mediaKind"><option value="auto" data-i18n="mediaAuto">自动识别</option><option value="tv" data-i18n="mediaTV">剧集</option><option value="movie" data-i18n="mediaMovie">电影</option></select><label for="mediaQuery" data-i18n="mediaTitle">标题</label><input id="mediaQuery" autocomplete="off"><label for="mediaYear" data-i18n="mediaYear">年份（可选）</label><input id="mediaYear" type="number" step="1"><button id="mediaSearchBtn" type="submit" data-i18n="mediaSearch">搜索元数据</button></div>
  </form>
  <fieldset id="mediaCandidateChoices"><legend data-i18n="mediaCandidates">选择元数据</legend><div id="mediaCandidates"></div></fieldset>
  <div id="mediaPreview" class="section"></div>
  <p id="mediaStatus" role="status" aria-live="polite"></p>
  <pre id="mediaJobResult" hidden></pre>
  <button id="mediaApplyBtn" type="button" onclick="applyMediaScrape()" disabled data-i18n="mediaApply">开始刮削并移动</button>
</dialog>
<dialog id="supportLightbox" aria-labelledby="supportLightboxTitle" onclick="closeSupportQr()" onclose="supportQrClosed()"><h2 id="supportLightboxTitle"></h2><img id="supportLightboxImg" alt=""><p class="supportHint" data-i18n="supportLightboxHint">按 Esc 或点击任意位置关闭</p><button type="button" class="secondary" data-i18n="mediaClose">关闭</button></dialog>
<script>
let selectedCode=null, selectedActress=null, selectedDownloadPage='running', lang='zh', currentDownloadClient='gopeed';
let resourceSort={key:null,dir:'desc'};
const T={zh:{rated:'高评价',wanted:'最想要',wantedRefresh:'同步榜单',subtitle:'搜打撤！找演员->找片->下片->刮削整理资源 只需要这一个站点',home:'主页',downloads:'下载',codes:'番号',actresses:'女优',settings:'设置',contactSponsor:'联系作者/打赏',supportIntro:'欢迎通过 Telegram 联系作者；如果 JavMaster 对你有帮助，也欢迎随缘打赏支持项目继续维护。',telegramContact:'Telegram 联系方式',sponsorRequest:'求赞助',sponsorText1:'这个项目为本人使用 AI 制作，token 消耗巨大，请求路过的大哥大姐行行好。',sponsorText2:'如果 JavMaster 对你有帮助，欢迎随缘赞助。收款码中的个人头像 / ID 信息已做遮挡处理；Telegram 卡片展示的是作者的联系账号 @FOW_T。',supportScanHint:'点击二维码可放大，方便用另一台设备扫码；在手机上可直接点下方按钮打开对应 App。',enlargeQr:'放大二维码',wechatSponsor:'微信赞助',alipaySponsor:'支付宝赞助',paypalSponsor:'PayPal Tip Jar',openTelegram:'打开 Telegram',openAlipay:'手机打开支付宝',openPaypal:'打开 PayPal',wechatHint:'请用另一台设备扫码，或在微信中长按识别',supportLightboxHint:'按 Esc 或点击任意位置关闭',refreshSelectedWorks:'重新抓取',updates:'资源更新提示',runningDownloads:'正在下载',downloading:'正在下载',completedDownloads:'下载完成',openDownloader:'打开下载器',webuiUrl:'网页端地址',webuiOptional:'可选；留空使用连接地址，外网访问可填写反代地址',webuiAria2:'填写 AriaNg 等网页端地址，不能填写 JSON-RPC 地址',scrapeAll:'刮削全部 JAV',confirmScrapeAll:'确定按顺序刮削已识别的 JAV 下载完成任务？普通影视和未知类型将跳过。',noCompletedToScrape:'没有可刮削的下载完成任务',clearCompletedDownloads:'清空下载完成列表',confirmClearCompletedDownloads:'确定清空下载完成列表？不会删除任何文件。',clearDoneDone:'下载完成列表已清空',noTasks:'No tasks.',refresh:'刷新',codeWatchlist:'番号列表',add:'添加',searchAll:'搜索全部',resources:'资源',filter:'筛选',actressWatchlist:'女优列表',works:'作品',language:'语言',autoSearch:'自动运行番号搜索',save:'保存',restartNote:'Discord Token / Bot 开关需要重启容器后生效。',maintenance:'维护',clean:'清理垃圾文件',push:'推送下载',remove:'删除',searching:'搜索中...',adding:'添加中...',searchDone:'搜索完成',addDone:'已添加，列表已更新',changePassword:'修改网页登录密码',passwordNote:'默认账号 admin，默认密码 123456。修改后请用新密码重新登录。',logout:'退出登录',passwordChanged:'密码已修改，请重新登录',previewImages:'女优作品显示预览图片',addToWatchlist:'添加到番号列表',added:'已添加',addingCode:'添加中...',refreshWorks:'更新作品',updatingWorks:'更新作品中...',updateWorksDone:'作品更新完成',pushQueued:'推送中，正在等待下载器任务出现...',pushDone:'推送完成，下载器已出现该番号任务',pushTimeout:'已发送推送，但暂未在下载器任务列表看到该番号',autoRemoveCodeAfterPush:'番号推送完成后自动从番号列表删除',downloadCompletionNotifyEnabled:'下载完成后 Discord 播报'},en:{rated:'Best Rated',wanted:'Most Wanted',wantedRefresh:'Sync chart',subtitle:'Web GUI + Discord Bot Console',home:'Home',downloads:'Downloads',codes:'Codes',actresses:'Actresses',settings:'Settings',contactSponsor:'Contact / Sponsor',supportIntro:'Contact the author on Telegram. If JavMaster has been useful to you, sponsorship is also welcome and helps keep the project maintained.',telegramContact:'Telegram contact',sponsorRequest:'Sponsorship',sponsorText1:'This project was built by me with the help of AI, and the token usage has been huge. If you happen to pass by and feel generous, any support would be greatly appreciated.',sponsorText2:'If JavMaster is useful to you, feel free to sponsor the project. Personal avatar / ID details in the payment QR codes are masked; the Telegram card intentionally shows the author contact handle @FOW_T.',supportScanHint:'Click a QR code to enlarge it and scan it from another device; on a phone, use the buttons below to open the app directly.',enlargeQr:'Enlarge QR code',wechatSponsor:'WeChat sponsor',alipaySponsor:'Alipay sponsor',paypalSponsor:'PayPal Tip Jar',openTelegram:'Open Telegram',openAlipay:'Open Alipay on phone',openPaypal:'Open PayPal',wechatHint:'Scan from another device, or long-press the code inside WeChat',supportLightboxHint:'Press Esc or click anywhere to close',refreshSelectedWorks:'Re-fetch',updates:'Resource Updates',runningDownloads:'Downloading',downloading:'Downloading',completedDownloads:'Completed Downloads',openDownloader:'Open downloader',webuiUrl:'Web UI URL',webuiOptional:'Optional; uses the connection URL when empty. Set a public URL for remote access.',webuiAria2:'Enter an AriaNg or other Web UI URL, not the JSON-RPC endpoint.',scrapeAll:'Scrape all JAV',confirmScrapeAll:'Scrape identified completed JAV tasks sequentially? TV/movie and unknown tasks will be skipped.',noCompletedToScrape:'No completed downloads to scrape',clearCompletedDownloads:'Clear completed list',confirmClearCompletedDownloads:'Clear the completed downloads list? No files will be deleted.',clearDoneDone:'Completed downloads list cleared',noTasks:'No tasks.',refresh:'Refresh',codeWatchlist:'Code Watchlist',add:'Add',searchAll:'Search All',resources:'Resources',filter:'Filter',actressWatchlist:'Actress Watchlist',works:'Works',language:'Language',autoSearch:'Auto code search',save:'Save',restartNote:'Discord token / bot toggle requires container restart.',maintenance:'Maintenance',clean:'Clean junk',push:'Push',remove:'Remove',searching:'Searching...',adding:'Adding...',searchDone:'Search complete',addDone:'Added. List updated.',changePassword:'Change web login password',passwordNote:'Default username is admin and default password is 123456. Log in again after changing it.',logout:'Log out',passwordChanged:'Password changed. Please log in again.',previewImages:'Show preview images for actress works',addToWatchlist:'Add to watchlist',added:'Added',addingCode:'Adding...',refreshWorks:'Update works',updatingWorks:'Updating works...',updateWorksDone:'Works update complete',pushQueued:'Pushing and waiting for the downloader task...',pushDone:'Push complete. Matching downloader task detected.',pushTimeout:'Push sent, but no matching downloader task appeared yet.',autoRemoveCodeAfterPush:'Auto-remove code from watchlist after push completes',downloadCompletionNotifyEnabled:'Notify Discord when downloads complete'}};
Object.assign(T.zh,{normalMediaSettings:'普通影视刮削',showsOutputPath:'剧集输出目录',moviesOutputPath:'电影输出目录',normalMediaSettingsNote:'同一剧集的多集文件归入同一剧集目录；校验成功后移动源文件，只保留整理后的一份。',mediaScrape:'影视刮削',mediaClose:'关闭',mediaPreserveNote:'成功校验后移动影片和字幕，只保留目标目录中的一份；原下载路径不能继续做种。关闭窗口不会取消后台任务。',mediaKind:'类型',mediaAuto:'自动识别',mediaTV:'剧集',mediaMovie:'电影',mediaTitle:'标题',mediaYear:'年份（可选）',mediaSearch:'搜索元数据',mediaCandidates:'选择元数据',mediaApply:'开始刮削并移动',mediaConfirmMove:'确认移动这些影片和字幕？目标完整校验后会删除对应源文件，只保留整理后的一份。原路径将不能继续做种。',mediaNoCandidates:'未找到匹配项，请修改标题、类型或年份后重试。',mediaFiles:'文件数',mediaDestination:'目标目录',mediaSkipped:'跳过',mediaPreviewing:'正在生成预览…',mediaReconnecting:'连接中断，正在恢复已提交任务的结果；请勿重复创建任务。',mediaRunning:'正在后台刮削…',mediaDone:'刮削并移动完成（仅保留目标影片）',mediaError:'刮削失败',mediaYearError:'请输入整数年份',mediaPreviewReady:'请核对目标目录和文件列表，然后确认开始。',mediaUnsafe:'预览未明确确认移动规则，不能开始；请重新预览。'});
Object.assign(T.en,{normalMediaSettings:'TV / Movie scraping',showsOutputPath:'TV output directory',moviesOutputPath:'Movie output directory',normalMediaSettingsNote:'Episodes of one series share one folder. Verified videos/subtitles are moved, retaining only the organized library copy.',mediaScrape:'TV / Movie scrape',mediaClose:'Close',mediaPreserveNote:'Videos and subtitles are moved after verification; only the library copy remains. The old path can no longer seed. Closing this dialog does not cancel background jobs.',mediaKind:'Type',mediaAuto:'Auto',mediaTV:'TV series',mediaMovie:'Movie',mediaTitle:'Title',mediaYear:'Year (optional)',mediaSearch:'Search metadata',mediaCandidates:'Select metadata',mediaApply:'Scrape and move',mediaConfirmMove:'Move these videos and subtitles? After destination verification, the corresponding source files will be removed. Only the library copy remains; the original path can no longer seed.',mediaNoCandidates:'No matches. Edit the title, type or year and try again.',mediaFiles:'File count',mediaDestination:'Destination',mediaSkipped:'Skipped',mediaPreviewing:'Preparing preview…',mediaReconnecting:'Connection interrupted; recovering the submitted move result. Do not create another job.',mediaRunning:'Scraping in background…',mediaDone:'Scrape and move complete (library copy only)',mediaError:'Scrape failed',mediaYearError:'Enter an integer year',mediaPreviewReady:'Check the destination and file list, then confirm to start.',mediaUnsafe:'Preview does not confirm verified move semantics; preview again.'});
Object.assign(T.zh,{javScrapeSettings:'JAV 刮削设置',webTitleSettings:'网页标题翻译',webTitleTranslationTarget:'自动翻译网页标题为',webTitleShortcut:'网页标题翻译已关闭 · 打开设置',titleTranslationTarget:'新刮削的 NFO 标题语言',translationOff:'关闭（保留原题）',translationZh:'简体中文',translationEn:'英语',translationJa:'日语',languageSaveFailed:'界面语言未保存，请重试。'});
Object.assign(T.en,{javScrapeSettings:'JAV scraping',webTitleSettings:'Webpage title translation',webTitleTranslationTarget:'Automatically translate webpage titles to',webTitleShortcut:'Webpage title translation is off · Open settings',titleTranslationTarget:'NFO title language for new scrapes',translationOff:'Off (keep original)',translationZh:'Simplified Chinese',translationEn:'English',translationJa:'Japanese',languageSaveFailed:'Interface language was not saved. Please try again.'});
Object.assign(T.zh,{
 "javOutputDir": "JAV 输出目录",
 "removeScrapedTask": "刮削成功后移除已完成的下载任务（不删除媒体）",
 "providerLabel": "网页与 NFO 共用的翻译服务",
 "provider_google_v1": "Google V1（默认，非官方）",
 "provider_mymemory": "MyMemory（匿名）",
 "provider_deepl": "DeepL API",
 "provider_google_cloud": "Google Cloud Translation",
 "provider_azure": "Azure Translator",
 "provider_local": "本地服务（可选，须已安装）",
 "titleTranslationHint": "默认关闭。保存网页目标后，仅将当前可见的日文作品原题发送给所选翻译服务；网页目标为日语时保留原题。NFO 目标仅用于新刮削。选择在线服务即同意向该第三方分享标题。失败时保留原题，不会改用其他服务或付费接口。界面语言独立设置。",
 "help_google_v1": "采用 LLPlayer 风格的非官方 Google 接口：无需注册或密钥，无服务保障（SLA），接口可能限流或失效。",
 "help_mymemory": "匿名访问 MyMemory，无需注册或密钥；有每日限额。",
 "link_limits": "匿名额度",
 "help_deepl": "需要 DeepL API 密钥。新 API Developer 方案免费额度为累计 100 万字符，不重置。旧 API Free 每月 50 万字符，不再接受新注册。",
 "link_deepl": "注册 DeepL API Developer",
 "link_plans": "方案与额度",
 "keyLabel": "API 密钥",
 "help_google_cloud": "需要单独的 Google Cloud API 密钥。先为项目启用结算和 Cloud Translation API；可能产生费用。与无需密钥的 Google V1 不同。",
 "link_cloud": "注册 Google Cloud",
 "link_setup": "启用翻译 API",
 "help_azure": "需要单独的 Azure Translator 资源密钥。区域资源还需填写与资源匹配的区域；费用取决于定价层级。",
 "link_azure": "注册 Azure",
 "link_resource": "创建 Translator 资源",
 "azureRegion": "Azure 资源区域",
 "help_local": "仅使用已有翻译服务，不会安装引擎或模型。只有服务确实运行在本机时才是离线翻译。日译中可能经英语中转而误译。",
 "titleTranslationWarning": "未配置本地服务地址（JAVMASTER_TRANSLATE_URL）；将使用原题。",
 "keySaved": "已保存密钥；留空保持不变。",
 "keyMissing": "尚未保存密钥。",
 "settingsSaveFailed": "设置未保存。请检查输入后重试。",
 "settingsWarning": "设置已保存，但部分更改未生效。"
});
Object.assign(T.en,{
 "javOutputDir": "JAV output directory",
 "removeScrapedTask": "Remove the completed download task after a successful scrape (keep media)",
 "providerLabel": "Translator for webpage and NFO titles",
 "provider_google_v1": "Google V1 (default, unofficial)",
 "provider_mymemory": "MyMemory (anonymous)",
 "provider_deepl": "DeepL API",
 "provider_google_cloud": "Google Cloud Translation",
 "provider_azure": "Azure Translator",
 "provider_local": "Local service (optional, existing installation)",
 "titleTranslationHint": "Off by default. Saving a webpage target sends visible Japanese catalog titles only to the selected translator; a Japanese webpage target keeps the original. The NFO target applies only to new scrapes. An online provider receives those titles. On failure the original is kept; there is no fallback to another provider or paid API. The interface language is independent.",
 "help_google_v1": "Uses an unofficial Google endpoint in the style of LLPlayer. No registration, key or service guarantee (SLA); requests may be limited or stop working.",
 "help_mymemory": "Uses anonymous MyMemory access without registration or a key. A daily limit applies.",
 "link_limits": "Anonymous limits",
 "help_deepl": "Requires a DeepL API key. The new API Developer plan includes 1,000,000 free characters total, with no reset. Legacy API Free includes 500,000 per month and is closed to new signups.",
 "link_deepl": "Sign up for DeepL API Developer",
 "link_plans": "Plans and limits",
 "keyLabel": "API key",
 "help_google_cloud": "Requires a separate Google Cloud API key. Enable billing and the Cloud Translation API for the project; charges may apply. This is not the keyless Google V1 service.",
 "link_cloud": "Sign up for Google Cloud",
 "link_setup": "Set up Cloud Translation",
 "help_azure": "Requires a separate Azure Translator resource key. For a regional resource, enter its matching region. Charges depend on the pricing tier.",
 "link_azure": "Sign up for Azure",
 "link_resource": "Create a Translator resource",
 "azureRegion": "Azure resource region",
 "help_local": "Uses an existing translation service; no engine or model is installed. Translation is offline only if the service actually runs locally. Japanese-to-Chinese translation may go through English and lose meaning.",
 "titleTranslationWarning": "No local service address is configured (JAVMASTER_TRANSLATE_URL); the original title will be used.",
 "keySaved": "Key saved; leave blank to keep it.",
 "keyMissing": "No key saved.",
 "settingsSaveFailed": "Settings were not saved. Check the fields and try again.",
 "settingsWarning": "Settings saved with warnings; some changes were not applied."
});
Object.assign(T.zh,{"skipContent":"跳至内容","archiveLabel":"影片档案","navLabel":"工作区","archiveDesk":"影片档案工作台","overview":"馆藏总览","overviewIntro":"查看下载器状态、追踪列表和最新资源动态。","transfersIntro":"管理正在下载的任务，整理已完成的影片。","codesIntro":"从列表选择番号，查看和筛选对应资源。","actressIntro":"从列表选择女优，查看作品和更新。","chartIntro":"浏览 JavLibrary 榜单，查看收录状态。","settingsIntro":"配置下载器、定时更新和媒体整理。","downloader":"当前下载器","noUpdates":"暂无资源更新","emptyCodes":"尚未追踪番号","emptyActresses":"尚未追踪女优","noWorks":"没有符合条件的作品","collection":"追踪馆藏","operations":"工作台","charts":"JavLibrary 榜单","systemLabel":"系统","generalSettings":"界面偏好","taskName":"任务名称","speed":"速度","progress":"进度","state":"状态","actions":"操作","taskPeers":"连接数","scrapeTarget":"刮削目标","taskPause":"暂停","taskResume":"开始","javScrapeAction":"JAV 刮削","sourceLink":"来源页面","resourceName":"资源名称","resourceSize":"大小","fresh":"已刷新","newWorkLabel":"新作品","worksLoading":"正在加载作品…","compilation":"合集/总集","noTasks":"暂无任务","jfMember":"已经在Jellyfin库","doneLabel":"下载完成","rangeFrom":"起始日期","workLimit":"作品数量","minSize":"最小 GB","maxSize":"最大 GB","keywordFilter":"关键词","codeEntry":"添加番号","actressEntry":"添加女优","sCode":"自动搜索番号","sActor":"自动更新女优作品","onCode":"启用自动搜索番号","onActor":"启用自动更新女优作品","scheduleMode":"运行方式","every":"间隔运行","daily":"每天定时","hours":"小时","runTime":"每天运行时间","clientSetup":"下载器连接","clientNote":"推送资源和下载列表会使用当前选择的下载器","enableJellyfin":"启用 Jellyfin 库检查","keepSecret":"留空保持不变","userName":"用户名","userOptional":"用户名（可选）","pwLabel":"密码","currentPw":"当前密码","newPw":"新密码，至少 6 位","testCheck":"检查","gopeedPath":"Gopeed 容器内路径","qbPath":"qBittorrent 容器内路径","ariaPath":"Aria2 容器/主机路径","downloadPath":"下载目录","botTokenLabel":"Bot Token","gopeedConnection":"Gopeed 连接","gopeedTest":"测试 Gopeed","qbittorrentConnection":"qBittorrent 连接","qbittorrentTest":"测试 qBittorrent","aria2Connection":"Aria2 连接","aria2Test":"测试 Aria2","jellyfinConnection":"Jellyfin 连接","jellyfinTest":"测试 Jellyfin","gopeedUrlLabel":"Gopeed API URL","qbittorrentUrlLabel":"qBittorrent WebUI URL","aria2UrlLabel":"Aria2 JSON-RPC URL","jellyfinUrlLabel":"Jellyfin URL","gopeedTokenLabel":"Gopeed API Token","aria2SecretLabel":"Aria2 RPC Secret","jellyfinApiKeyLabel":"Jellyfin API Key"});
Object.assign(T.en,{"skipContent":"Skip to content","archiveLabel":"Film archive","navLabel":"Workspace","archiveDesk":"Film archive workstation","overview":"Archive overview","overviewIntro":"Downloader status, watchlists and recent activity.","transfersIntro":"Manage active transfers and organize completed downloads.","codesIntro":"Select a code to browse its available resources.","actressIntro":"Select an actress to browse her works and updates.","chartIntro":"Browse the JavLibrary chart and check library status.","settingsIntro":"Configure connections, schedules and media organization.","downloader":"Downloader","noUpdates":"No new resource updates","emptyCodes":"No codes on your watchlist","emptyActresses":"No actresses on your watchlist","noWorks":"No matching works","collection":"Collection","operations":"Workspace","charts":"JavLibrary charts","systemLabel":"System","generalSettings":"Interface preferences","taskName":"Task name","speed":"Speed","progress":"Progress","state":"Status","actions":"Actions","taskPeers":"Peers","scrapeTarget":"Scrape destination","taskPause":"Pause","taskResume":"Resume","javScrapeAction":"JAV scrape","sourceLink":"Source page","resourceName":"Resource name","resourceSize":"Size","fresh":"Refreshed","newWorkLabel":"New work","worksLoading":"Loading works…","compilation":"Compilation","noTasks":"No tasks.","jfMember":"In Jellyfin","doneLabel":"Downloaded","rangeFrom":"From date","workLimit":"Work count","minSize":"Min GB","maxSize":"Max GB","keywordFilter":"Keyword","codeEntry":"Code to track","actressEntry":"Actress to track","sCode":"Scheduled code search","sActor":"Scheduled actress updates","onCode":"Enable scheduled code search","onActor":"Enable scheduled actress updates","scheduleMode":"Schedule mode","every":"At intervals","daily":"Daily","hours":"Hours","runTime":"Run time","clientSetup":"Downloader connections","clientNote":"Resource pushes and task lists use the selected downloader.","enableJellyfin":"Check library status with Jellyfin","keepSecret":"Leave blank to keep the current value","userName":"Username","userOptional":"Username (optional)","pwLabel":"Password","currentPw":"Current password","newPw":"New password, at least 6 characters","testCheck":"Check","gopeedPath":"Gopeed container path","qbPath":"qBittorrent container path","ariaPath":"Aria2 container or host path","downloadPath":"Download directory","botTokenLabel":"Bot token","gopeedConnection":"Gopeed connection","gopeedTest":"Test Gopeed","qbittorrentConnection":"qBittorrent connection","qbittorrentTest":"Test qBittorrent","aria2Connection":"Aria2 connection","aria2Test":"Test Aria2","jellyfinConnection":"Jellyfin connection","jellyfinTest":"Test Jellyfin","gopeedUrlLabel":"Gopeed API URL","qbittorrentUrlLabel":"qBittorrent WebUI URL","aria2UrlLabel":"Aria2 JSON-RPC URL","jellyfinUrlLabel":"Jellyfin URL","gopeedTokenLabel":"Gopeed API Token","aria2SecretLabel":"Aria2 RPC Secret","jellyfinApiKeyLabel":"Jellyfin API Key"});
// Sponsor QR lightbox: a native modal <dialog> (focus trap + Esc); any click closes it.
let supportQrTrigger=null;
function openSupportQr(btn){const d=document.getElementById('supportLightbox'),img=document.getElementById('supportLightboxImg'),title=document.getElementById('supportLightboxTitle');const thumb=btn&&btn.querySelector('img');if(!d||!img||!thumb)return;img.src=thumb.getAttribute('src')||'';img.alt=thumb.getAttribute('alt')||'';const h=btn.closest&&btn.closest('.supportBox')?.querySelector('h3');if(title)title.textContent=h?h.textContent:'';supportQrTrigger=btn;if(typeof d.showModal==='function'){if(!d.open)d.showModal()}else{d.setAttribute('open','')}}
function closeSupportQr(){const d=document.getElementById('supportLightbox');if(!d)return;if(typeof d.close==='function'){if(d.open)d.close()}else if(d.hasAttribute('open')){d.removeAttribute('open');supportQrClosed()}}
function supportQrClosed(){const t=supportQrTrigger;supportQrTrigger=null;if(t&&typeof t.focus==='function')t.focus()}
function tr(k){return (T[lang]||T.zh)[k]||k} function applyLang(){document.querySelectorAll('[data-i18n]').forEach(e=>e.textContent=tr(e.dataset.i18n));document.querySelectorAll('[data-placeholder]').forEach(e=>e.placeholder=tr(e.dataset.placeholder));document.documentElement.lang=lang==='zh'?'zh-CN':'en';document.querySelectorAll('[data-ui-lang]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.uiLang===lang)))}
// Settings is authoritative. Ignore preference reads spanning a write and protect
// the settings dropdown's unsaved preview from the periodic health response.
let languageRevision=0, languageWriting=false, languageDraft=false;
function displayLanguage(value){lang=value==='en'?'en':'zh';document.getElementById('language').value=lang;applyLang()}
function lockLanguageWrites(locked){
 languageWriting=locked;languageRevision++;
 document.querySelectorAll('[data-ui-lang]').forEach(e=>e.setAttribute('aria-disabled',String(locked)));
 document.getElementById('language').disabled=locked;document.getElementById('settingsSave').disabled=locked;
}
async function setHeaderLanguage(value){
 if(languageWriting)return;
 const previous=lang, status=document.getElementById('languageStatus');
 lockLanguageWrites(true);status.textContent='';displayLanguage(value);
 try{await api('/api/settings',{method:'POST',body:JSON.stringify({language:value})});languageDraft=false}
 catch(e){displayLanguage(previous);status.textContent=tr('languageSaveFailed')}
 finally{lockLanguageWrites(false)}
}
async function saveSettingsForm(){
 if(languageWriting)return;
 lockLanguageWrites(true);
 try{await saveSettings();languageDraft=false} catch(e){log(tr('settingsSaveFailed'))} finally{lockLanguageWrites(false)}
}
async function api(url,opts={}){const r=await fetch(url,{headers:{'Content-Type':'application/json'},...opts});if(r.status===401){location.href='/';throw new Error('Login required')}if(!r.ok){const error=new Error(await r.text());error.status=r.status;throw error}return await r.json()}function esc(s){return String(s??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]))}function coverSrc(u){const b=btoa(String.fromCharCode(...new TextEncoder().encode(String(u))));return '/api/cover/v2/'+b.replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'')}function jsArg(v){return esc(JSON.stringify(String(v??'')))}function safeUrl(u){const s=String(u??'').trim();return /^https?:\/\//i.test(s)?s:'#'}function safeHref(u){const s=String(u??'').trim();return /^(https?:\/\/|magnet:\?)/i.test(s)?s:'#'}function log(x){document.getElementById('log').textContent=typeof x==='string'?x:JSON.stringify(x,null,2)}
// Only explicit catalog fields enter this renderer. Never infer titles from page text.
function sourceMovieTitle(value, code=''){
 const title=typeof value==='string'?value.trim():'';
 // Match the route's conservative payload rules so a filename-like value cannot reject its entire batch.
 const normalized=title.normalize('NFKC');
 const unsafe=/[/\\<>@]|^[a-z]:|(?:https?|ftp|file|data|magnet|urn):|www\.|%[a-f0-9]{2}|\.(?:[a-z][a-z0-9]{0,15}|7z|\d{3})(?![a-z0-9])|(?<![a-z0-9])(?:\d{3,4}p|[xh][ ._-]?26[45]|web[ ._-]?dl|blu[ ._-]?ray|hevc)(?![a-z0-9])|[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/iu;
 if(!title||title.toUpperCase()===String(code).toUpperCase()||title.length>500||unsafe.test(normalized))return esc(value);
 return `<span data-movie-original="${esc(title)}"><span>${esc(title)}</span><small class="muted" hidden></small></span>`;
}
const displayTitles=(()=>{
 const mark='[data-movie-original]', cache=new Map(), visible=new Set();
 let target='',provider='',root=null,io=null,mut=null,epoch=0,busy=false,timer=0,readSeq=0,appliedRead=0;
 function rootNow(){
  if(document.hidden||!target||target==='ja'||typeof IntersectionObserver==='undefined')return null;
  const active=document.querySelector('.page.active'), dialog=document.querySelector('dialog[open]');
  if(dialog)return active?.id==='downloads'&&dialog.id==='mediaScrapeDialog'?dialog:null;
  return ['wanted','rated','actresses'].includes(active?.id)?active:null;
 }
 function paint(node,result){
  const original=node.dataset.movieOriginal,label=node.firstElementChild,small=node.lastElementChild;
  if(result && result!==original){
   if(label.textContent===result&&!small.hidden)return;
   label.textContent=result;
   label.lang=target; small.textContent=original;small.hidden=false;small.style.display='block';
  }else if(!small.hidden){label.textContent=original;label.removeAttribute('lang');small.textContent='';small.hidden=true;small.style.display='';}
 }
 function schedule(){if(!busy&&!timer&&visible.size)timer=setTimeout(pump,50)}
 function onScreen(node){
  const r=node.getBoundingClientRect();return node.isConnected&&root?.contains(node)&&r.width>0&&r.height>0&&r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth;
 }
 async function pump(){
  timer=0;if(busy||!root||root!==rootNow())return;
  const batch=new Set(),version=epoch;
  for(const node of visible){
   if(!onScreen(node))continue;
   const original=node.dataset.movieOriginal;
   if(cache.has(original)){paint(node,cache.get(original));continue;}
   batch.add(original);if(batch.size===8)break;
  }
  if(!batch.size)return;
  busy=true;const titles=[...batch];let results=new Map();
  try{
   const {data}=await api('/api/display-titles/translate',{method:'POST',body:JSON.stringify({titles})});
   if(data?.target===target&&(!provider||data.provider===provider)&&Array.isArray(data.items)){
    for(const item of data.items)if(batch.has(item?.original)&&typeof item.translated==='string'&&item.translated.trim())results.set(item.original,item.translated);
   }
  }catch{/* Fail closed. A failed title is not retried on every poll or scroll. */}
  finally{
   if(epoch===version && root===rootNow()){
    for(const s of titles){cache.set(s,results.get(s)||null);if(cache.size>512)cache.delete(cache.keys().next().value);}
   }
   busy=false;schedule();
  }
 }
 function visit(tree,fn){if(tree.nodeType!==1)return;if(tree.matches(mark))fn(tree);tree.querySelectorAll(mark).forEach(fn)}
 function bind(force=false){
  const next=rootNow();if(!force&&next===root)return;
  ++epoch;io?.disconnect();mut?.disconnect();visible.clear();if(timer){clearTimeout(timer);timer=0;}root=next;if(!root)return;
  const version=epoch;
  io=new IntersectionObserver(entries=>{
   if(version!==epoch)return;
   for(const entry of entries){if(entry.isIntersecting&&entry.intersectionRatio>0)visible.add(entry.target);else visible.delete(entry.target)}schedule();
  },{threshold:[0,0.001]});
  mut=new MutationObserver(records=>{
   if(version!==epoch)return;
   for(const record of records){
    for(const el of record.removedNodes)visit(el,n=>{visible.delete(n);io.unobserve(n)});
    for(const el of record.addedNodes)visit(el,n=>io.observe(n));
   }
  });
  root.querySelectorAll(mark).forEach(n=>io.observe(n));mut.observe(root,{childList:true,subtree:true});
 }
 function settings(data,seq){
  if(!data||seq<appliedRead||!Object.hasOwn(data,'web_title_translation_target'))return;
  appliedRead=seq;
  const value=['zh','en','ja'].includes(data.web_title_translation_target)?data.web_title_translation_target:'',p=data.title_translation_provider||'';
  if(target===value&&provider===p)return;
  target=value;provider=p;cache.clear();document.querySelectorAll(mark).forEach(n=>paint(n,null));
  document.querySelectorAll('[data-display-hint]').forEach(n=>n.hidden=!!target);bind(true);
 }
 document.addEventListener?.('visibilitychange',()=>bind());
 return {bind,settings,read:()=>++readSeq};
})();
function openDisplaySettings(){
 document.querySelector('.tab[data-i18n="settings"]').click();
 const input=document.getElementById('webTitleTranslationTarget');input.focus();input.scrollIntoView({block:'center'});
}
function openArchiveNav(){const drawer=document.getElementById('navDrawer');drawer.append(document.getElementById('archiveNav'));drawer.showModal();document.getElementById('navToggle').setAttribute('aria-expanded','true');drawer.querySelector('.tab.active')?.focus()}
function restoreArchiveNav(){document.getElementById('railSlot').append(document.getElementById('archiveNav'));const toggle=document.getElementById('navToggle');toggle.setAttribute('aria-expanded','false');if(toggle.offsetWidth)toggle.focus()}
if(typeof matchMedia==='function')matchMedia('(max-width:800px)').addEventListener('change',e=>{const d=document.getElementById('navDrawer');if(!e.matches&&d.open)d.close()});
function showTab(id){document.querySelectorAll('.page').forEach(p=>p.classList.toggle('active',p.id===id));const key=id==='support'?'contactSponsor':id;
 document.querySelectorAll('.tab').forEach(b=>{const current=b.dataset.i18n===key;b.classList.toggle('active',current);if(current)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current')});
 const crumb=document.getElementById('archiveCrumb');crumb.dataset.i18n=key;crumb.textContent=tr(key);
 const drawer=document.getElementById('navDrawer');if(drawer.open)drawer.close();window.scrollTo(0,0); if(id==='wanted'||id==='rated')loadWanted(false,id); if(id==='downloads')loadDownloads(); if(id==='codes')loadCodes(); if(id==='actresses')loadActresses(); if(id==='settings')loadSettings(); if(id==='home')loadHealth(); displayTitles.bind();}
function chartWorkCard(x,i){
 const zh=lang!=='en'; const tag=(cls,label)=>`<span class="pill ${cls}">${label}</span>`;
 const badges=[x.in_jellyfin?tag('ok',zh?'已在 Jellyfin 库':'In Jellyfin'):x.jellyfin_unavailable?tag('muted',zh?'Jellyfin 状态未知':'Jellyfin unavailable'):'', x.downloading?tag('warn',zh?'正在下载':'Downloading'):x.download_done?tag('newBadge',zh?'下载完成':'Downloaded'):'',x.in_watchlist?tag('watchlistBadge',zh?'已在番号列表':'On watchlist'):''].join(' ');
 const add=x.in_watchlist||x.in_jellyfin||x.downloading||x.download_done?'':`<button type="button" data-chart-code="${esc(x.code)}" onclick="addChartCode(this)">${tr('addToWatchlist')}</button>`;
 return `<article class="card chartEntry"><a href="${esc(safeUrl(x.url))}" target="_blank" rel="noopener noreferrer">${x.image?`<img loading="lazy" alt="" class="jacket" src="${esc(coverSrc(x.image))}" onerror="this.hidden=true">`:''}<strong><span class="rankMark">${String(i+1).padStart(2,'0')}</span> ${esc(x.code)}</strong><div>${sourceMovieTitle(x.title,x.code)}</div></a><div class="row" style="margin-top:8px">${badges}${add}</div></article>`;
}
const chartAdds=new Set();
async function addChartCode(button){
 const code=button.dataset.chartCode;if(chartAdds.has(code))return;chartAdds.add(code);
 const buttons=()=>Array.from(document.querySelectorAll('[data-chart-code]')).filter(el=>el.dataset.chartCode===code);
 for(const el of buttons()){el.disabled=true;el.textContent=tr('addingCode');}
 try{const {data}=await api('/api/watchlist/codes',{method:'POST',body:JSON.stringify({codes:code})});
 if(![...(data.added||[]),...(data.existed||[])].includes(code.toUpperCase()))throw new Error((data.errors||[]).join('; ')||'Not added');
 for(const el of buttons()){const badge=document.createElement('span');badge.className='pill watchlistBadge';badge.textContent=lang==='en'?'On watchlist':'已在番号列表';el.replaceWith(badge);}
 }catch(e){for(const el of buttons()){el.disabled=false;el.textContent=tr('addToWatchlist');}const status=button.closest('section')?.querySelector('[aria-live]');if(status)status.textContent=e.message;}
 finally{chartAdds.delete(code);}
}
const chartBusy=new Set();
async function loadWanted(force=false,id='wanted'){
 if(chartBusy.has(id))return;chartBusy.add(id); const endpoint=id==='rated'?'/api/best-rated':'/api/most-wanted';
 const btn=document.getElementById(id+'Refresh'),status=document.getElementById(id+'Status'),list=document.getElementById(id+'List'),zh=lang!=='en';
 btn.disabled=true;status.textContent=zh?'正在读取榜单…':'Loading chart…';
 try{const {data}=await api(force?endpoint+'/refresh':endpoint,force?{method:'POST'}:{});
 list.innerHTML=data.items.map(chartWorkCard).join('')||`<p class="emptyState">${zh?'暂无榜单条目':'No chart entries yet'}</p>`;
 status.textContent=(data.stale?(zh?'上游暂不可用，显示上次榜单 · ':'Source unavailable; showing saved chart · '):'')+(zh?'上次同步：':'Last synced: ')+new Date(data.updated*1000).toLocaleString();
 }catch(e){status.textContent=zh?'榜单暂不可用，请稍后重试。':'Chart unavailable. Please try again later.';}finally{btn.disabled=false;chartBusy.delete(id);}
}
function markUpdatesSeenIfHome(count){if(!count)return;const home=document.getElementById('home');if(!home?.classList.contains('active'))return;setTimeout(async()=>{if(!document.getElementById('home')?.classList.contains('active'))return;try{await api('/api/updates/seen',{method:'POST'})}catch(e){console.warn('mark updates seen failed',e)}},2000)}
function markActressUpdateSeenFor(name){if(!name)return;setTimeout(async()=>{if(!document.getElementById('actresses')?.classList.contains('active'))return;if(selectedActress!==name)return;try{const res=await api('/api/watchlist/actresses/seen',{method:'POST',body:JSON.stringify({name})});if(res.data?.cleared){await loadActresses();await loadHealth()}}catch(e){console.warn('mark actress update seen failed',e)}},2000)}
async function loadHealth(){const revision=languageRevision,seq=displayTitles.read();const {data}=await api('/api/health');if(revision===languageRevision&&!languageWriting)displayTitles.settings(data.settings,seq);if(revision===languageRevision&&!languageWriting&&!languageDraft&&data.settings?.language)displayLanguage(data.settings.language);const g=data.gopeed||{};const client=g.client||data.settings?.download_client||'gopeed';currentDownloadClient=client;const label={gopeed:'Gopeed',qbittorrent:'qBittorrent',aria2:'Aria2'}[client]||client;const detail=g.downloadDir||g.configured_download_path||g.url||g.version?.version||g.version||g.error||g.message||'';document.getElementById('cards').innerHTML=`<div class="card"><div class="muted" data-i18n="downloader">${tr('downloader')}</div><div class="num clientName">${esc(label)} <small class="${g.ok?'ok':'warn'}">${g.ok?'● OK':'◇ ERR'}</small></div><div class="muted">${esc(detail)}</div></div><div class="card"><div class="muted" data-i18n="downloads">${tr('downloads')}</div><div class="num">${esc(data.running_count??'—')}</div></div><div class="card"><div class="muted" data-i18n="codes">${tr('codes')}</div><div class="num">${esc(data.code_watchlist_count??'—')}</div></div><div class="card"><div class="muted" data-i18n="actresses">${tr('actresses')}</div><div class="num">${esc(data.actress_watchlist_count??'—')}</div></div>`;const codeUpdates=(data.updates||[]).map(u=>`<div class="updatesRow"><span class="pill warn">${tr('codes')}</span> ${esc(u.code)} +${u.count}: ${esc(u.latest?.title||'')}</div>`);const actressUpdates=(data.actress_updates||[]).map(u=>`<div class="updatesRow"><span class="pill newBadge">${tr('actresses')}</span> ${esc(u.name)}: ${esc(u.old)} → ${esc(u.latest)}</div>`);const allUpdates=codeUpdates.concat(actressUpdates);document.getElementById('updates').innerHTML=allUpdates.join('')||`<span class="muted" data-i18n="noUpdates">${tr('noUpdates')}</span>`;markUpdatesSeenIfHome(allUpdates.length)}
function isPausedTaskStatus(st){return /pause|paused|stopped/i.test(String(st||''))}
function taskTable(rows,page='running'){if(!rows.length)return `<p class="muted">${tr('noTasks')}</p>`;return `<table><thead><tr><th>${tr('taskName')}</th><th>${tr('progress')}</th><th>${tr('speed')}</th><th>${tr('taskPeers')}</th><th>${tr('state')}</th><th>${tr('actions')}</th></tr></thead><tbody>`+rows.map(t=>{const st=String(t.status||'');const id=String(t.id||'');const paused=isPausedTaskStatus(st);const action=paused?'resume':'pause';const label=tr(paused?'taskResume':'taskPause');const mediaLabel=t.media_type==='jav'?'JAV':t.media_type==='tv_movie'?(lang==='zh'?'普通影视（剧集/电影）':'TV / Movie'):(lang==='zh'?'未知':'Unknown');const mediaClass=t.media_type==='jav'?'mediaJav':t.media_type==='tv_movie'?'mediaTv':'';const ctl=page==='done'?(t.media_type==='tv_movie'?`<button class="secondary" onclick='openMediaScrape(${esc(JSON.stringify(id))})'>${lang==='zh'?'影视刮削':'TV / Movie scrape'}</button> `:t.media_type==='jav'&&t.jav_scrape_eligible===true?`<button class="secondary" onclick='scrapeTask(${esc(JSON.stringify(id))},this)'>${tr('javScrapeAction')}</button> `:''):`<button class="secondary" onclick='controlTask(${esc(JSON.stringify(id))},${JSON.stringify(action)},this)'>${label}</button> `;return `<tr><td class="name">${esc(t.short_name)} <span class="pill ${mediaClass}" title="${esc(t.media_type_reason||mediaLabel)}">${mediaLabel}</span></td><td data-caption="${tr('progress')}">${esc(t.progress_text)}${Number.isFinite(t.progress)?`<progress class="transferMeter" max="100" value="${Math.max(0,Math.min(100,t.progress))}" aria-label="${tr('progress')}"></progress>`:''}</td><td data-caption="${tr('speed')}">↓ ${esc(t.download_speed_text)}<br>↑ ${esc(t.upload_speed_text)}</td><td data-caption="${tr('taskPeers')}"><span class="pill">${esc(t.active_peers)}/${esc(t.total_peers)}</span></td><td data-caption="${tr('state')}"><span class="pill">${esc(st)}</span></td><td>${ctl}<button class="danger" onclick='deleteTask(${esc(JSON.stringify(id))})'>${tr('remove')}</button></td></tr>`}).join('')+'</tbody></table>'}
// A dialog instance owns its responses; closing never cancels backend work.
const mediaJobs=new Map();
let mediaView=null;
function mediaElement(id){return document.getElementById(id)}
function mediaCurrent(view){return mediaView===view&&mediaElement('mediaScrapeDialog').open}
function mediaBusy(view){
 if(!mediaCurrent(view))return;
 const job=mediaJobs.get(view.taskId),running=job&&(job.status==='running'||job.status==='starting'||job.status==='recovering');
 const busy=view.busy||running;
 ['mediaSearchBtn','mediaQuery','mediaKind','mediaYear','mediaCandidateChoices'].forEach(id=>mediaElement(id).disabled=!!busy);
 mediaElement('mediaApplyBtn').disabled=!!busy||!view.preview||view.preview.source_removed_after_verification!==true||view.preview.operation!=='move'||view.preview.source_preserved!==false||!view.preview.files?.length||!!job;
}
function stopMediaPolling(view){if(view?.timer){clearTimeout(view.timer);view.timer=null}}
function closeMediaScrape(){stopMediaPolling(mediaView);mediaView=null;mediaElement('mediaScrapeDialog').close()}
mediaElement('mediaScrapeDialog').addEventListener('close',()=>{if(!mediaElement('mediaScrapeDialog').open){displayTitles.bind();stopMediaPolling(mediaView);mediaView=null}});
mediaElement('mediaScrapeDialog').addEventListener('cancel',event=>{event.preventDefault();closeMediaScrape()});
async function openMediaScrape(taskId){
 stopMediaPolling(mediaView);
 const view={taskId:String(taskId),busy:false,searchToken:null,preview:null,timer:null};mediaView=view;
 ['mediaCandidates','mediaPreview'].forEach(id=>mediaElement(id).innerHTML='');
 mediaElement('mediaJobResult').textContent='';mediaElement('mediaJobResult').hidden=true;
 mediaElement('mediaStatus').textContent='';mediaElement('mediaQuery').value='';mediaElement('mediaYear').value='';mediaElement('mediaKind').value='auto';
 const dialog=mediaElement('mediaScrapeDialog');if(!dialog.open)dialog.showModal();displayTitles.bind(true);mediaBusy(view);
 const job=mediaJobs.get(view.taskId);
 if(job){
  if(job.preview){view.preview=job.preview;view.sourceTitle=job.sourceTitle;renderMediaPreview(job.preview,view.sourceTitle)}
  renderMediaJob(view,job);
  if(job.pending)await job.pending;
  if(!mediaCurrent(view))return;
  renderMediaJob(view,job);
  if(job.status==='running')await pollMediaJob(view,job);else if(job.status==='recovering')await submitMediaJob(view,job);
 }else await searchMediaScrape(true);
}
async function searchMediaScrape(infer=false){
 const view=mediaView;if(!view||!mediaCurrent(view)||view.busy)return;
 const job=mediaJobs.get(view.taskId);if(job&&(job.status==='running'||job.status==='starting'||job.status==='recovering'))return;
 const yearValue=mediaElement('mediaYear').value.trim(),year=infer||!yearValue?null:Number(yearValue);
 if(year!==null&&!Number.isInteger(year)){mediaElement('mediaStatus').textContent=tr('mediaYearError');return}
 const body={query:infer?null:mediaElement('mediaQuery').value.trim()||null,kind:infer?'auto':mediaElement('mediaKind').value,year};
 stopMediaPolling(view);mediaJobs.delete(view.taskId);view.busy=true;view.searchToken=null;view.preview=null;
 mediaElement('mediaJobResult').textContent='';mediaElement('mediaJobResult').hidden=true;
 mediaElement('mediaCandidates').innerHTML='';mediaElement('mediaPreview').innerHTML='';mediaElement('mediaStatus').textContent=tr('searching');mediaBusy(view);
 try{
  const {data}=await api(`/api/tasks/${encodeURIComponent(view.taskId)}/media/search`,{method:'POST',body:JSON.stringify(body)});
  if(!mediaCurrent(view))return;
  view.searchToken=data.search_token;view.candidates=data.candidates||[];view.movieSearch=data.query?.kind==='movie';
  mediaElement('mediaQuery').value=data.query?.title||'';mediaElement('mediaKind').value=data.query?.kind||'auto';mediaElement('mediaYear').value=String(data.query?.year??'');
  mediaElement('mediaCandidates').innerHTML=view.candidates.map((candidate,index)=>`<button type="button" class="secondary mediaCandidate" onclick="previewMediaScrape(${index})"><strong>${view.movieSearch&&Object.keys(candidate.ProviderIds||{}).length?sourceMovieTitle(candidate.Name):esc(candidate.Name)}</strong> (${esc(candidate.ProductionYear??'—')})<br><span>${esc(Object.entries(candidate.ProviderIds||{}).map(([provider,id])=>`${provider}: ${id}`).join(' · '))}</span><br><span class="muted">${esc(candidate.Overview||'')}</span></button>`).join('')||`<p>${esc(tr('mediaNoCandidates'))}</p>`;
  mediaElement('mediaStatus').textContent=`${tr('mediaFiles')}: ${data.file_count??0}`;
 }catch(error){if(mediaCurrent(view))mediaElement('mediaStatus').textContent=error.message}
 finally{if(mediaCurrent(view)){view.busy=false;mediaBusy(view)}}
}
function renderMediaPreview(data,sourceTitle){
 const files=data.files||[],skipped=data.skipped||[];
 mediaElement('mediaPreview').innerHTML=`<h3>${data.title===sourceTitle?sourceMovieTitle(sourceTitle):esc(data.title)} · ${esc(data.kind==='tv'?tr('mediaTV'):tr('mediaMovie'))}</h3><div class="mediaPath"><strong>${esc(tr('mediaDestination'))}:</strong> ${esc(data.output_dir)}</div><p>${esc(tr('mediaFiles'))}: ${files.length}</p><ul>${files.map(file=>`<li class="mediaPath">${esc(file.source)} → ${esc(file.destination)}</li>`).join('')}</ul><p>${esc(tr('mediaSkipped'))}: ${skipped.length}</p><ul>${skipped.map(file=>`<li class="mediaPath">${esc(typeof file==='string'?file:JSON.stringify(file))}</li>`).join('')}</ul>`;
}
async function previewMediaScrape(index){
 const view=mediaView;if(!view||!mediaCurrent(view)||view.busy||mediaJobs.has(view.taskId)||!view.searchToken||!Number.isInteger(index)||!view.candidates?.[index])return;
 view.busy=true;view.preview=null;mediaElement('mediaPreview').innerHTML=`<h3>${tr('mediaFiles')}</h3>`;mediaElement('mediaStatus').textContent=tr('mediaPreviewing');mediaBusy(view);
 try{
  const {data}=await api(`/api/tasks/${encodeURIComponent(view.taskId)}/media/preview`,{method:'POST',body:JSON.stringify({search_token:view.searchToken,index})});
  if(!mediaCurrent(view))return;
  view.preview=data;view.sourceTitle=view.movieSearch&&Object.keys(view.candidates[index].ProviderIds||{}).length?view.candidates[index].Name:null;renderMediaPreview(data,view.sourceTitle);mediaElement('mediaStatus').textContent=tr(data.operation==='move'&&data.source_removed_after_verification===true&&data.source_preserved===false?'mediaPreviewReady':'mediaUnsafe');
 }catch(error){if(mediaCurrent(view))mediaElement('mediaStatus').textContent=error.message}
 finally{if(mediaCurrent(view)){view.busy=false;mediaBusy(view)}}
}
function renderMediaJob(view,job){
 if(!mediaCurrent(view))return;
 mediaElement('mediaStatus').textContent=job.status==='done'?tr('mediaDone'):job.status==='error'?`${tr('mediaError')}: ${job.error||''}`:tr(job.status==='recovering'?'mediaReconnecting':'mediaRunning');
 mediaElement('mediaJobResult').textContent=job.result?JSON.stringify(job.result,null,2):'';
 mediaElement('mediaJobResult').hidden=!job.result;mediaBusy(view);
}
function scheduleMediaPoll(view,job){
 stopMediaPolling(view);
 if(mediaCurrent(view)&&mediaJobs.get(view.taskId)===job){if(job.status==='running')view.timer=setTimeout(()=>pollMediaJob(view,job),1500);else if(job.status==='recovering')view.timer=setTimeout(()=>submitMediaJob(view,job),1500);}
}
async function pollMediaJob(view,job){
 if(!mediaCurrent(view)||mediaJobs.get(view.taskId)!==job||job.status!=='running')return;
 view.timer=null;
 try{
  const {data}=await api(`/api/media/jobs/${encodeURIComponent(job.job_id)}`);
  if(!mediaCurrent(view)||mediaJobs.get(view.taskId)!==job)return;
  Object.assign(job,data);renderMediaJob(view,job);
 }catch(error){if(mediaCurrent(view)&&mediaJobs.get(view.taskId)===job){if(error.status===400||error.status===404){job.status='error';job.error=error.message;view.busy=false;renderMediaJob(view,job)}else{mediaElement('mediaStatus').textContent=`${tr('mediaRunning')} ${error.message}`}}}
 scheduleMediaPoll(view,job);
}
async function applyMediaScrape(){
 const view=mediaView;if(!view||!mediaCurrent(view)||view.busy||!view.preview?.preview_token||view.preview.source_removed_after_verification!==true||view.preview.operation!=='move'||view.preview.source_preserved!==false||!view.preview.files?.length||mediaJobs.has(view.taskId))return;
 if(!confirm(tr('mediaConfirmMove')))return;
 // Register before the request: close/reopen during submission must not duplicate it.
 const job={status:'starting',preview:view.preview,sourceTitle:view.sourceTitle};mediaJobs.set(view.taskId,job);view.busy=true;renderMediaJob(view,job);
 await submitMediaJob(view,job);
}
async function submitMediaJob(view,job){
 if(job.pending)return;
 job.pending=(async()=>{
  try{
   const {data}=await api(`/api/tasks/${encodeURIComponent(view.taskId)}/media/apply`,{method:'POST',body:JSON.stringify({preview_token:job.preview.preview_token,confirm_move:true})});
   Object.assign(job,data);
   // Apply retries can return a terminal status without its result; always
   // read job_status once so the user sees verified counts/recovery details.
   job.status='running';
  }catch(error){job.error=error.message;job.status=!error.status||error.status>=500?'recovering':'error'}
 })();
 await job.pending;delete job.pending;
 if(mediaCurrent(view)){view.busy=false;renderMediaJob(view,job);scheduleMediaPoll(view,job)}
}

function invalidateMediaSelection(){
 const view=mediaView;if(!view||!mediaCurrent(view)||view.busy)return;
 const job=mediaJobs.get(view.taskId);if(job&&(job.status==='running'||job.status==='starting'||job.status==='recovering'))return;
 view.searchToken=null;view.preview=null;view.candidates=[];
 mediaElement('mediaCandidates').innerHTML='';mediaElement('mediaPreview').innerHTML='';mediaBusy(view);
}
['mediaQuery','mediaKind','mediaYear'].forEach(id=>mediaElement(id).addEventListener('input',invalidateMediaSelection));
function showDownloadsPage(page){selectedDownloadPage=page;document.getElementById('downloadsRunningPane').style.display=page==='running'?'block':'none';document.getElementById('downloadsDonePane').style.display=page==='done'?'block':'none';document.getElementById('scrapeAllDoneBtn').style.display=page==='done'?'inline-block':'none';document.getElementById('clearDoneBtn').style.display=page==='done'?'inline-block':'none';document.getElementById('downloadsRunningTab').classList.toggle('active',page==='running');document.getElementById('downloadsDoneTab').classList.toggle('active',page==='done');loadDownloads().catch(()=>{})}async function loadRunning(){const {data}=await api('/api/tasks/running');document.getElementById('running').innerHTML=taskTable(data,'running')}async function loadDone(){const {data}=await api('/api/tasks/done');document.getElementById('done').innerHTML=taskTable(data,'done')}let downloadsInFlight=0;async function loadDownloads(){downloadsInFlight++;try{if(selectedDownloadPage==='done')await loadDone();else await loadRunning()}finally{downloadsInFlight--}}function pollDownloads(){if(document.hidden||downloadsInFlight>0||!document.getElementById('downloads')?.classList.contains('active'))return;loadDownloads().catch(()=>{})}async function clearDoneTasks(){if(!confirm(tr('confirmClearCompletedDownloads')))return;const btn=document.getElementById('clearDoneBtn');btn.disabled=true;btn.classList.add('busy');try{const res=await api('/api/tasks/done/clear',{method:'POST'});log(res);await loadDone();await loadHealth();alert(tr('clearDoneDone'))}catch(e){log(e.message);alert(e.message)}finally{btn.disabled=false;btn.classList.remove('busy')}}function bulkScrapeSummary(total,succeeded,failed,skipped=0){const base=lang==='zh'?`JAV 刮削结束：成功 ${succeeded}/${total}，跳过普通影视/未知 ${skipped}`:`JAV scrape finished: ${succeeded}/${total} succeeded; skipped TV/movie/unknown ${skipped}`;if(!failed.length)return base;const details=failed.map(x=>`${x.name}: ${x.error}`).join('\n');return `${base}${lang==='zh'?'，失败 '+failed.length:'; '+failed.length+' failed'}\n${details}`}async function scrapeAllDoneTasks(){const btn=document.getElementById('scrapeAllDoneBtn');const clearBtn=document.getElementById('clearDoneBtn');const status=document.getElementById('scrapeStatus');const {data}=await api('/api/tasks/done');const allTasks=data||[];const tasks=allTasks.filter(t=>t.jav_scrape_eligible===true);const skipped=allTasks.length-tasks.length;const selection=lang==='zh'?`JAV ${tasks.length} 个；跳过普通影视/未知 ${skipped} 个`:`JAV ${tasks.length}; skipped TV/movie/unknown ${skipped}`;if(!tasks.length){if(status)status.textContent=selection;alert(selection);return}if(!confirm(`${tr('confirmScrapeAll')}\n${selection}`))return;const out=document.getElementById('doneScrapeOutputPath')?.value||'/downloads/JAV_Sorted';const failed=[];let succeeded=0;btn.disabled=true;clearBtn.disabled=true;btn.classList.add('busy');try{for(const task of tasks){if(status)status.innerHTML=`<span class="spinner"></span>${lang==='zh'?'正在刮削':'Scraping'} ${succeeded+failed.length+1}/${tasks.length}：${esc(task.short_name||task.id)}`;try{await api(`/api/tasks/${encodeURIComponent(task.id)}/scrape`,{method:'POST',body:JSON.stringify({scrape_output_path:out})});succeeded++}catch(e){failed.push({name:task.short_name||task.id,error:e.message})}}const summary=bulkScrapeSummary(tasks.length,succeeded,failed,skipped);if(status)status.textContent=summary;log({bulk_scrape:{total:tasks.length,succeeded,failed,skipped}});alert(summary);await loadDone();await loadHealth()}finally{btn.disabled=false;clearBtn.disabled=false;btn.classList.remove('busy')}}async function scrapeTask(id,btn){const out=document.getElementById('doneScrapeOutputPath')?.value||'/downloads/JAV_Sorted';const status=document.getElementById('scrapeStatus');const old=btn?btn.innerHTML:'';if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML='<span class="spinner"></span>刮削中'}if(status)status.innerHTML='<span class="spinner"></span>正在刮削…';try{const res=await api(`/api/tasks/${encodeURIComponent(id)}/scrape`,{method:'POST',body:JSON.stringify({scrape_output_path:out})});log(res);if(status)status.textContent='刮削完成';alert('刮削完成：'+(res.data?.output_path||out));await loadDone()}catch(e){if(status)status.textContent=e.message;log(e.message);alert(e.message)}finally{if(btn){btn.disabled=false;btn.classList.remove('busy');btn.innerHTML=old||'刮削'}}}
async function deleteTask(id){if(!confirm(lang==='zh'?'删除该任务及其本地文件？':'Delete this task and its files?'))return;try{log(await api(`/api/tasks/${encodeURIComponent(id)}/delete`,{method:'POST',body:JSON.stringify({confirm_delete:true})}))}catch(e){log(e.message);alert(e.message);return}await refreshAll()}async function controlTask(id,action,btn){const old=btn?btn.innerHTML:'';if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${action==='pause'?'暂停中':'开始中'}`;}try{const res=await api(`/api/tasks/${encodeURIComponent(id)}/${action}`,{method:'POST'});log(res);await loadDownloads();await loadHealth()}catch(e){log(e.message);alert(e.message)}finally{if(btn){btn.disabled=false;btn.classList.remove('busy');btn.innerHTML=old}}}
function recently(ts,windowSec=900){return ts&&((Date.now()/1000)-Number(ts)<windowSec)}let codeRows=[],codeListSeq=0,resourceSeq=0;
function chooseNearbyCode(previous,rows,current){
 const available=new Set(rows.map(row=>row.code));
 if(available.has(current))return current;
 const at=previous.findIndex(row=>row.code===current);
 if(at>=0){
  for(let d=1;d<previous.length;d++){
   for(const i of [at+d,at-d])if(previous[i]&&available.has(previous[i].code))return previous[i].code;
  }
 }
 return rows[0]?.code??null;
}
function renderCodes(data){document.getElementById('codeList').innerHTML=data.map(c=>`<div class="codeItem ${c.has_resources?'hot':''} ${recently(c.last_checked)?'refreshed':''} ${selectedCode===c.code?'active':''}" onclick="selectCode(${jsArg(c.code)})"><button class="pickItem" type="button" aria-pressed="${selectedCode===c.code}"><b>${esc(c.code)}</b></button> <span class="pill">${esc(c.count||0)}</span>${recently(c.last_checked)?`<span class="pill newBadge" data-i18n="fresh">${tr('fresh')}</span>`:''}<button class="danger" aria-label="${tr('remove')} ${esc(c.code)}" onclick="event.stopPropagation();removeCode(${jsArg(c.code)})">×</button><div class="muted">${esc(c.latest_title||c.error||'')}</div></div>`).join('')||`<p class="muted" data-i18n="emptyCodes">${tr('emptyCodes')}</p>`;}
function setSelectedCode(c){
 const changed=selectedCode!==c;selectedCode=c;
 document.getElementById('selectedCode').textContent=c||'-';
 if(changed||!c){resourceSeq++;document.getElementById('resources').innerHTML='';}
 return changed;
}
async function loadCodes(refreshDetails=false,preferred=null){
 const seq=++codeListSeq;const {data}=await api('/api/watchlist/codes');
 if(seq!==codeListSeq)return;
 const next=chooseNearbyCode(codeRows,data,preferred??selectedCode);
 const changed=setSelectedCode(next);codeRows=data;renderCodes(codeRows);
 if(next&&(changed||refreshDetails))await loadResources();
}
async function selectCode(c){setSelectedCode(c);renderCodes(codeRows);await loadResources();}
async function addCodes(){const input=document.getElementById('codesInput');const btn=document.getElementById('addCodesBtn');const status=document.getElementById('codeStatus');const raw=input.value.trim();if(!raw)return;btn.disabled=true;btn.classList.add('busy');status.innerHTML=`<span class="spinner"></span>${tr('adding')}`;try{const res=await api('/api/watchlist/codes',{method:'POST',body:JSON.stringify({codes:raw})});log(res);input.value='';await loadCodes(true,res.data?.added?.[0]);await loadHealth();status.textContent=tr('addDone');setTimeout(()=>loadCodes().catch(()=>{}),2500)}catch(e){status.textContent=e.message;log(e.message)}finally{btn.disabled=false;btn.classList.remove('busy')}}async function removeCode(c){log(await api(`/api/watchlist/codes/${encodeURIComponent(c)}`,{method:'DELETE'}));await loadCodes();await loadHealth()}async function refreshCodes(){const btn=document.getElementById('refreshCodesBtn');const status=document.getElementById('codeStatus');btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${tr('searching')}`;status.innerHTML=`<span class="spinner"></span>${tr('searching')}`;try{const res=await api('/api/watchlist/codes/refresh',{method:'POST'});log(res);await loadCodes();await loadHealth();status.textContent=tr('searchDone')}catch(e){status.textContent=e.message;log(e.message)}finally{btn.disabled=false;btn.classList.remove('busy');btn.textContent=tr('searchAll')}}
function setResourceSort(key){if(resourceSort.key===key){resourceSort.dir=resourceSort.dir==='desc'?'asc':'desc'}else{resourceSort={key,dir:'desc'}};loadResources()}function resourceSortLabel(key,label){const active=resourceSort.key===key;const arrow=active?(resourceSort.dir==='desc'?' ↓':' ↑'):'';return `<button class="sortBtn ${active?'active':''}" onclick="setResourceSort('${key}')">${label}${arrow}</button>`}function sortedResources(rows){const arr=[...(rows||[])];if(!resourceSort.key)return arr;const dir=resourceSort.dir==='desc'?-1:1;arr.sort((a,b)=>{let av=0,bv=0;if(resourceSort.key==='size'){av=Number(a.size_bytes||0);bv=Number(b.size_bytes||0)}else if(resourceSort.key==='sl'){av=Number(a.seeders||0);bv=Number(b.seeders||0);if(av===bv){return (Number(a.leechers||0)-Number(b.leechers||0))*(resourceSort.dir==='desc'?1:-1)}}if(av===bv)return String(a.title||'').localeCompare(String(b.title||''));return av>bv?dir:-dir});return arr}
async function loadResources(){const code=selectedCode,seq=++resourceSeq;if(!code)return;const qs=new URLSearchParams();['minGb','maxGb','kw'].forEach(id=>{const v=document.getElementById(id).value;if(v)qs.set(id==='kw'?'keyword':id.replace('Gb','_gb').toLowerCase(),v)});const {data}=await api(`/api/resources/${encodeURIComponent(code)}?${qs}`);if(seq!==resourceSeq||selectedCode!==code)return;const rows=sortedResources(data);document.getElementById('resources').innerHTML=`<table><thead><tr><th>${tr('resourceName')}</th><th>${resourceSortLabel('size',tr('resourceSize'))}</th><th>${resourceSortLabel('sl','S/L')}</th><th></th></tr></thead><tbody>`+rows.map(r=>`<tr><td class="name"><a href="${esc(safeHref(r.link))}" target="_blank" rel="noopener noreferrer">${esc(r.title)}</a></td><td>${esc(r.size_text)}</td><td>${esc(r.seeders)}/${esc(r.leechers)}</td><td><button onclick="pushResource(${jsArg(r.link)},${jsArg(r.code)},this,${jsArg(r.infohash||'')})">${tr('push')}</button></td></tr>`).join('')+'</tbody></table>'}function downloaderLabel(c){return {gopeed:'Gopeed',qbittorrent:'qBittorrent',aria2:'Aria2'}[c]||c||'downloader'}async function pushResource(link,code,btn,infohash){const status=document.getElementById('codeStatus');const old=btn?btn.innerHTML:'';await loadHealth().catch(()=>{});const client=currentDownloadClient||'gopeed';if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${tr('push')}`;}if(status)status.innerHTML=`<span class="spinner"></span>${tr('pushQueued')} (${downloaderLabel(client)})`;try{const res=await api('/api/resources/push',{method:'POST',body:JSON.stringify({link,code:code||selectedCode,download_client:client,infohash:infohash||null})});log(res);const used=res.data?.client||client;if(status)status.textContent=(res.data?.task_found?tr('pushDone'):tr('pushTimeout'))+` (${downloaderLabel(used)})`;await loadCodes(true);await loadDownloads().catch(()=>{});await loadHealth();}catch(e){if(status)status.textContent=e.message;log(e.message)}finally{if(btn){btn.disabled=false;btn.classList.remove('busy');btn.innerHTML=old||tr('push')}}}
async function loadActresses(){const {data}=await api('/api/watchlist/actresses');const newCount=data.filter(a=>a.has_new_work).length;document.getElementById('actressList').innerHTML=data.map(a=>`<div class="codeItem ${selectedActress===a.name?'active':''} ${recently(a.last_checked)?'refreshed':''} ${a.has_new_work?'hot newWork':''}" onclick="selectActress(${jsArg(a.name)})"><button class="pickItem" type="button" aria-pressed="${selectedActress===a.name}"><b>${esc(a.name)}</b></button> <span class="pill">${esc(a.latest_seen||'')}</span>${a.has_new_work?`<span class="pill newBadge" data-i18n="newWorkLabel">${tr('newWorkLabel')}</span>`:''}${recently(a.last_checked)?`<span class="pill">#${esc(a.refresh_order||'')}</span>`:''}<button class="danger" aria-label="${tr('remove')} ${esc(a.name)}" onclick="event.stopPropagation();removeActress(${jsArg(a.name)})">×</button><div class="muted">${a.has_new_work?(a.new_work_title?sourceMovieTitle(a.new_work_title,a.latest_seen):'刷新发现新作品'):esc(a.last_error||'')}</div></div>`).join('')||`<p class="muted" data-i18n="emptyActresses">${tr('emptyActresses')}</p>`;if(!selectedActress&&data[0])selectActress(data[0].name)}async function selectActress(name){if(selectedActress!==name&&document.getElementById('actresses').classList.contains('active'))displayTitles.bind(true);selectedActress=name;document.getElementById('selectedActress').textContent=name;document.getElementById('works').innerHTML='<p class="muted"><span class="spinner"></span><span class="textZh">正在加载作品…</span><span class="textEn">Loading works…</span></p>';loadActresses().catch(()=>{});await loadWorks();markActressUpdateSeenFor(selectedActress)}async function addActress(){log('Searching...');log(await api('/api/watchlist/actresses',{method:'POST',body:JSON.stringify({name:document.getElementById('actressInput').value})}));document.getElementById('actressInput').value='';await loadActresses();await loadHealth()}async function removeActress(name){log(await api(`/api/watchlist/actresses/${encodeURIComponent(name)}`,{method:'DELETE'}));if(selectedActress===name)selectedActress=null;await loadActresses();await loadHealth()}function workCard(w){const img=w.image?`<img class="workCover" loading="lazy" src="${coverSrc(w.image)}" alt="" onerror="this.closest('.workCard').classList.add('noCover');this.remove()">`:'';const btn=w.in_watchlist?`<button class="addedBtn" disabled>${tr('added')}</button>`:(w.in_jellyfin||w.download_done)?'':`<button id="workAdd_${esc(w.code)}" onclick="addWorkCode(${jsArg(w.code)})">${tr('addToWatchlist')}</button>`;const jf=w.in_jellyfin?`<span class="pill ok" data-i18n="jfMember">${tr('jfMember')}</span>`:'';const dl=w.downloading?`<span class="pill warn" data-i18n="downloading">${tr('downloading')}</span>`:'';const done=w.download_done?`<span class="pill doneBadge" data-i18n="doneLabel">${tr('doneLabel')}</span>`:'';return `<div class="card workCard ${w.image?'':'noCover'}">${img}<div><b>${esc(w.code)}</b> <span class="pill">${esc(w.date)}</span> ${w.is_compilation?`<span class="pill warn">${tr('compilation')}</span>`:''}${jf}${dl}${done}<div>${sourceMovieTitle(w.title,w.code)}</div><div class="row" style="margin-top:8px"><a target="_blank" rel="noopener noreferrer" href="${esc(safeUrl(w.url))}">${tr('sourceLink')}</a>${btn}</div></div></div>`}async function addWorkCode(code){const btn=document.getElementById(`workAdd_${code}`);if(btn){btn.disabled=true;btn.textContent=tr('addingCode')}const res=await api('/api/watchlist/codes',{method:'POST',body:JSON.stringify({codes:code})});log(res);await loadCodes();await loadHealth();await loadWorks()}let worksReq=0;async function loadWorks(){if(!selectedActress)return;const req=++worksReq;const box=document.getElementById('works');box.innerHTML='<p class="muted"><span class="spinner"></span><span class="textZh">正在加载作品…</span><span class="textEn">Loading works…</span></p>';const qs=new URLSearchParams({count:document.getElementById('workCount').value||5});if(document.getElementById('since').value)qs.set('since',document.getElementById('since').value);const {data}=await api(`/api/actresses/${encodeURIComponent(selectedActress)}/works?${qs}`);if(req!==worksReq)return;box.innerHTML=data.works.map(workCard).join('')||`<p class="muted" data-i18n="noWorks">${tr('noWorks')}</p>`}
// Live re-scrape of the selected actress (POST: it writes the watchlist cache).
async function refreshSelectedWorks(){if(!selectedActress)return;const name=selectedActress;const req=++worksReq;const box=document.getElementById('works');const btn=document.getElementById('refreshWorksBtn');if(btn)btn.disabled=true;box.innerHTML='<p class="muted"><span class="spinner"></span><span class="textZh">正在加载作品…</span><span class="textEn">Loading works…</span></p>';try{const body={count:parseInt(document.getElementById('workCount').value,10)||5,since:document.getElementById('since').value||''};const {data}=await api(`/api/actresses/${encodeURIComponent(name)}/works/refresh`,{method:'POST',body:JSON.stringify(body)});if(req!==worksReq)return;box.innerHTML=data.works.map(workCard).join('')||`<p class="muted" data-i18n="noWorks">${tr('noWorks')}</p>`;loadActresses().catch(()=>{})}catch(e){if(req===worksReq)box.innerHTML=`<p class="muted">${esc(e.message)}</p>`}finally{if(btn)btn.disabled=false}}
// Only edited inputs from the selected provider can cross the settings boundary.
const providerKeys = {deepl:'deepl_api_key', google_cloud:'google_translate_api_key', azure:'azure_translate_key'};
const providerIds = ['google_v1','mymemory','deepl','google_cloud','azure','local'];
function showTranslationProvider(){
 const selected=document.getElementById('titleTranslationProvider').value;
 for(const id of providerIds){
  document.getElementById('providerPanel_'+id).hidden=id!==selected;
  if(id!==selected && providerKeys[id]){const input=document.getElementById(providerKeys[id]); input.value=''; delete input.dataset.edited}
 }
}
function loadTranslationSettings(data){
 document.getElementById('webTitleTranslationTarget').value=data.web_title_translation_target||'';
 document.getElementById('titleTranslationTarget').value=data.title_translation_target||'';
 document.getElementById('titleTranslationProvider').value=data.title_translation_provider||(data.title_translation_target?'local':'google_v1');
 document.getElementById('titleTranslationWarning').hidden=(data.title_translation_local_configured ?? data.title_translation_configured)===true;
 const region=document.getElementById('azure_translate_region'); region.value=data.azure_translate_region||''; delete region.dataset.edited;
 for(const key of Object.values(providerKeys)){
  const input=document.getElementById(key),hint=document.getElementById(key+'_hint');
  input.value=''; delete input.dataset.edited;
  hint.dataset.i18n=data[key+'_set']===true?'keySaved':'keyMissing'; hint.textContent=tr(hint.dataset.i18n);
 }
 showTranslationProvider();
}
function addTranslationSettings(body){
 const provider=document.getElementById('titleTranslationProvider').value;
 body.web_title_translation_target=document.getElementById('webTitleTranslationTarget').value;
 body.title_translation_provider=provider;
 const key=providerKeys[provider];
 if(key){const input=document.getElementById(key); if(input.dataset.edited && input.value.trim())body[key]=input.value.trim(); input.value=''; delete input.dataset.edited}
 const region=document.getElementById('azure_translate_region');
 if(provider==='azure' && region.dataset.edited)body.azure_translate_region=region.value.trim();
}
for(const id of [...Object.values(providerKeys),'azure_translate_region']){
 document.getElementById(id)?.addEventListener('input',e=>{e.target.dataset.edited='1'});
}
document.getElementById('titleTranslationProvider')?.addEventListener('change',showTranslationProvider);
function setScheduleGroup(prefix){const mode=document.getElementById(prefix+'SearchMode')?.value||'interval';const interval=document.getElementById(prefix+'IntervalGroup');const daily=document.getElementById(prefix+'DailyGroup');if(interval)interval.style.display=mode==='interval'?'inline-flex':'none';if(daily)daily.style.display=mode==='daily'?'inline-flex':'none'}function updateScheduleVisibility(){setScheduleGroup('code');setScheduleGroup('actress')}function updateDownloaderSettingsVisibility(){const c=document.getElementById('downloadClient')?.value||'gopeed';['gopeed','qbittorrent','aria2'].forEach(x=>{const el=document.getElementById(x+'SettingsPanel');if(el)el.style.display=x===c?'block':'none'})}async function loadSettings(){const revision=languageRevision,seq=displayTitles.read();const {data}=await api('/api/settings');if(revision===languageRevision&&!languageWriting){languageDraft=false;displayLanguage(data.language);displayTitles.settings(data,seq)}loadTranslationSettings(data);
document.getElementById('discordEnabled').checked=!!data.discord_enabled;document.getElementById('codeSearchEnabled').checked=!!data.code_search_enabled;document.getElementById('codeSearchMode').value=data.code_search_schedule_mode||'interval';document.getElementById('codeIntervalHours').value=data.code_search_interval_hours||6;document.getElementById('codeDailyTime').value=data.code_search_daily_time||'09:00';document.getElementById('actressSearchEnabled').checked=!!data.actress_search_enabled;document.getElementById('actressSearchMode').value=data.actress_search_schedule_mode||'interval';document.getElementById('actressIntervalHours').value=data.actress_search_interval_hours||12;document.getElementById('actressDailyTime').value=data.actress_search_daily_time||'09:30';updateScheduleVisibility();document.getElementById('downloadClient').value=data.download_client||'gopeed';document.getElementById('gopeedUrl').value=data.gopeed_url||'';document.getElementById('gopeedUsername').value=data.gopeed_username||'';document.getElementById('gopeedWebuiUrl').value=data.gopeed_webui_url||'';document.getElementById('gopeedDownloadPath').value=data.gopeed_download_path||'/app/Downloads/video';{const hint=document.getElementById('gopeedTokenHint');hint.dataset.i18n=data.gopeed_token_set?'keySaved':'keyMissing';hint.textContent=tr(hint.dataset.i18n)};document.getElementById('qbittorrentUrl').value=data.qbittorrent_url||'http://192.168.8.88:8080';document.getElementById('qbittorrentUsername').value=data.qbittorrent_username||'';document.getElementById('qbittorrentWebuiUrl').value=data.qbittorrent_webui_url||'';document.getElementById('qbittorrentDownloadPath').value=data.qbittorrent_download_path||'/downloads';{const hint=document.getElementById('qbittorrentPasswordHint');hint.dataset.i18n=data.qbittorrent_password_set?'keySaved':'keyMissing';hint.textContent=tr(hint.dataset.i18n)};document.getElementById('aria2Url').value=data.aria2_url||'http://192.168.8.88:6800/jsonrpc';document.getElementById('aria2WebuiUrl').value=data.aria2_webui_url||'';document.getElementById('aria2DownloadPath').value=data.aria2_download_path||'/downloads';{const hint=document.getElementById('aria2SecretHint');hint.dataset.i18n=data.aria2_secret_set?'keySaved':'keyMissing';hint.textContent=tr(hint.dataset.i18n)};document.getElementById('showsOutputPath').value=data.shows_output_path||'/shows';document.getElementById('moviesOutputPath').value=data.movies_output_path||'/movies';document.getElementById('scrapeOutputPath').value=data.scrape_output_path||'/downloads/JAV_Sorted';const doneOut=document.getElementById('doneScrapeOutputPath');if(doneOut)doneOut.value=data.scrape_output_path||'/downloads/JAV_Sorted';document.getElementById('scrapeRemoveTaskAfterSuccess').checked=!!data.scrape_remove_task_after_success;document.getElementById('previewImages').checked=data.preview_images!==false;document.getElementById('autoRemoveCodeAfterPush').checked=!!data.auto_remove_code_after_push;document.getElementById('downloadCompletionNotifyEnabled').checked=data.download_completion_notify_enabled!==false;document.getElementById('jellyfinEnabled').checked=!!data.jellyfin_enabled;document.getElementById('jellyfinUrl').value=data.jellyfin_url||'';{const hint=document.getElementById('jellyfinApiKeyHint');hint.dataset.i18n=data.jellyfin_api_key_set?'keySaved':'keyMissing';hint.textContent=tr(hint.dataset.i18n)};updateDownloaderSettingsVisibility()}async function saveSettings(){const body={language:document.getElementById('language').value,title_translation_target:document.getElementById('titleTranslationTarget').value,discord_enabled:document.getElementById('discordEnabled').checked,code_search_enabled:document.getElementById('codeSearchEnabled').checked,code_search_schedule_mode:document.getElementById('codeSearchMode').value,code_search_interval_hours:+document.getElementById('codeIntervalHours').value||6,code_search_daily_time:document.getElementById('codeDailyTime').value||'09:00',actress_search_enabled:document.getElementById('actressSearchEnabled').checked,actress_search_schedule_mode:document.getElementById('actressSearchMode').value,actress_search_interval_hours:+document.getElementById('actressIntervalHours').value||12,actress_search_daily_time:document.getElementById('actressDailyTime').value||'09:30',download_client:document.getElementById('downloadClient').value,gopeed_url:document.getElementById('gopeedUrl').value.trim(),gopeed_username:document.getElementById('gopeedUsername').value.trim(),gopeed_webui_url:document.getElementById('gopeedWebuiUrl').value.trim(),gopeed_download_path:document.getElementById('gopeedDownloadPath').value.trim(),qbittorrent_url:document.getElementById('qbittorrentUrl').value.trim(),qbittorrent_username:document.getElementById('qbittorrentUsername').value.trim(),qbittorrent_webui_url:document.getElementById('qbittorrentWebuiUrl').value.trim(),qbittorrent_download_path:document.getElementById('qbittorrentDownloadPath').value.trim(),aria2_url:document.getElementById('aria2Url').value.trim(),aria2_webui_url:document.getElementById('aria2WebuiUrl').value.trim(),aria2_download_path:document.getElementById('aria2DownloadPath').value.trim(),jellyfin_enabled:document.getElementById('jellyfinEnabled').checked,jellyfin_url:document.getElementById('jellyfinUrl').value.trim(),shows_output_path:document.getElementById('showsOutputPath').value.trim()||'/shows',movies_output_path:document.getElementById('moviesOutputPath').value.trim()||'/movies',scrape_output_path:document.getElementById('scrapeOutputPath').value.trim()||'/downloads/JAV_Sorted',scrape_remove_task_after_success:document.getElementById('scrapeRemoveTaskAfterSuccess').checked,preview_images:document.getElementById('previewImages').checked,auto_remove_code_after_push:document.getElementById('autoRemoveCodeAfterPush').checked,download_completion_notify_enabled:document.getElementById('downloadCompletionNotifyEnabled').checked};addTranslationSettings(body);const tok=document.getElementById('botToken').value;if(tok)body.bot_token=tok;const gtok=document.getElementById('gopeedToken').value;if(gtok)body.gopeed_token=gtok;const qpass=document.getElementById('qbittorrentPassword').value;if(qpass)body.qbittorrent_password=qpass;const asec=document.getElementById('aria2Secret').value;if(asec)body.aria2_secret=asec;const jfkey=document.getElementById('jellyfinApiKey').value;if(jfkey)body.jellyfin_api_key=jfkey;const saved=await api('/api/settings',{method:'POST',body:JSON.stringify(body)});displayTitles.settings(body,displayTitles.read());const warns=Array.isArray(saved?.data?.warnings)?saved.data.warnings:[];const wroteKey=Object.values(providerKeys).some(key=>Object.hasOwn(body,key));log(warns.length?(wroteKey?tr('settingsWarning'):'⚠️ '+warns.map(String).join('\n⚠️ ')):{ok:true});document.getElementById('gopeedToken').value='';document.getElementById('qbittorrentPassword').value='';document.getElementById('aria2Secret').value='';document.getElementById('jellyfinApiKey').value='';lang=body.language;applyLang();await loadHealth();await loadSettings();if(selectedActress)await loadWorks()}document.getElementById('language')?.addEventListener('change',e=>{languageRevision++;languageDraft=true;displayLanguage(e.target.value)});document.getElementById('codeSearchMode')?.addEventListener('change',updateScheduleVisibility);document.getElementById('actressSearchMode')?.addEventListener('change',updateScheduleVisibility);document.getElementById('downloadClient')?.addEventListener('change',updateDownloaderSettingsVisibility);async function testGopeed(){const status=document.getElementById('gopeedTestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={gopeed_url:document.getElementById('gopeedUrl').value.trim(),gopeed_username:document.getElementById('gopeedUsername').value.trim(),gopeed_webui_url:document.getElementById('gopeedWebuiUrl').value.trim(),gopeed_download_path:document.getElementById('gopeedDownloadPath').value.trim()};const gtok=document.getElementById('gopeedToken').value;if(gtok)body.gopeed_token=gtok;try{const res=await api('/api/gopeed/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};status.textContent=d.ok?`✅ 连接成功：${d.url} | Gopeed下载目录 ${d.gopeed_download_dir||'-'} | 本应用默认路径 ${d.configured_download_path||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function testQbittorrent(){const status=document.getElementById('qbittorrentTestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={qbittorrent_url:document.getElementById('qbittorrentUrl').value.trim(),qbittorrent_username:document.getElementById('qbittorrentUsername').value.trim(),qbittorrent_webui_url:document.getElementById('qbittorrentWebuiUrl').value.trim(),qbittorrent_download_path:document.getElementById('qbittorrentDownloadPath').value.trim()};const pass=document.getElementById('qbittorrentPassword').value;if(pass)body.qbittorrent_password=pass;try{const res=await api('/api/qbittorrent/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};status.textContent=d.ok?`✅ 连接成功：${d.url} | 版本 ${d.version||'-'} | 保存路径 ${d.configured_download_path||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function testAria2(){const status=document.getElementById('aria2TestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={aria2_url:document.getElementById('aria2Url').value.trim(),aria2_webui_url:document.getElementById('aria2WebuiUrl').value.trim(),aria2_download_path:document.getElementById('aria2DownloadPath').value.trim()};const secret=document.getElementById('aria2Secret').value;if(secret)body.aria2_secret=secret;try{const res=await api('/api/aria2/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};const ver=d.version?.version||'-';status.textContent=d.ok?`✅ 连接成功：${d.url} | 版本 ${ver} | 保存路径 ${d.configured_download_path||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function testJellyfin(){const status=document.getElementById('jellyfinTestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={jellyfin_enabled:document.getElementById('jellyfinEnabled').checked,jellyfin_url:document.getElementById('jellyfinUrl').value.trim()};const key=document.getElementById('jellyfinApiKey').value;if(key)body.jellyfin_api_key=key;try{const res=await api('/api/jellyfin/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};status.textContent=d.ok?`✅ 连接成功：${d.server_name||d.url} | 版本 ${d.version||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function changePassword(){const current_password=document.getElementById('currentPassword').value,new_password=document.getElementById('newPassword').value;if(!current_password||!new_password)return log('Password required');log(await api('/api/auth/password',{method:'POST',body:JSON.stringify({current_password,new_password})}));alert(tr('passwordChanged'));await logout()}async function logout(){await fetch('/api/auth/logout',{method:'POST'});location.href='/'}async function manualCheck(){log(await api('/api/check',{method:'POST'}));await refreshAll()}async function refreshActresses(){const btn=document.getElementById('refreshActressesBtn');const status=document.getElementById('actressStatus');let poll=null;if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${tr('updatingWorks')}`}if(status)status.innerHTML=`<span class="spinner"></span>${tr('updatingWorks')}（逐个女优刷新，间隔约 3 秒防反扒）`;poll=setInterval(()=>loadActresses().catch(()=>{}),1800);try{const res=await api('/api/watchlist/actresses/refresh',{method:'POST'});log(res);await loadActresses();await loadHealth();if(selectedActress)await loadWorks();if(res.data?.started||res.data?.running){if(status)status.textContent=res.data?.message||'女优作品刷新已在后台开始，页面会自动更新';[5000,15000,30000,60000,120000].forEach(ms=>setTimeout(()=>{loadActresses().catch(()=>{});if(selectedActress)loadWorks().catch(()=>{})},ms));}else{const u=res.data?.updates?.length||0;if(status)status.textContent=`${tr('updateWorksDone')}：检查 ${res.data?.checked||0} 个，发现新作品 ${u} 个`}}catch(e){if(status)status.textContent=e.message;log(e.message)}finally{if(poll)clearInterval(poll);if(btn){btn.disabled=false;btn.classList.remove('busy');btn.textContent=tr('refreshWorks')}}}function cleanConfirmText(paths){const names=paths.slice(0,30).map(p=>String(p).split(/[\\/]/).pop());const more=paths.length>30?(lang==='zh'?`\n…及其他 ${paths.length-30} 个文件`:`\n…and ${paths.length-30} more`):'';return (lang==='zh'?`将删除 ${paths.length} 个垃圾文件：`:`Delete ${paths.length} junk files:`)+'\n'+names.join('\n')+more}async function cleanJunk(){try{const pv=await api('/api/clean/preview');const paths=Array.isArray(pv.data?.paths)?pv.data.paths:[];if(!paths.length){const msg=lang==='zh'?'没有发现可清理的垃圾文件。':'No junk files found.';log(msg);alert(msg);return}if(!confirm(cleanConfirmText(paths)))return;log(await api('/api/clean',{method:'POST',body:JSON.stringify({confirm:true,paths})}))}catch(e){log(e.message);alert(e.message)}}async function refreshAll(){await Promise.all([loadHealth(),loadRunning().catch(()=>{}),loadCodes().catch(()=>{}),loadActresses().catch(()=>{})])}refreshAll();setInterval(pollDownloads,3000);setInterval(loadHealth,15000);
</script></body></html>
'''

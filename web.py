import asyncio
import base64
import os
import re
import secrets
import time
from urllib.parse import urljoin, urlparse
from typing import Literal

import aiohttp
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

import app_core
import normal_media_service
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
SESSION_TTL_SECONDS = 60 * 60 * 24 * 14
class _SessionStore(dict):
    """sid -> expiry timestamp. In memory: a restart logs everyone out.

    ``add``/``discard`` keep the old set-style API used by tests/tools.
    """

    def add(self, sid):
        self[sid] = time.time() + SESSION_TTL_SECONDS

    def discard(self, sid):
        self.pop(sid, None)


SESSIONS = _SessionStore()
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
_login_failures: dict[str, list[float]] = {}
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


class SettingsPayload(BaseModel):
    language: str | None = None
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


class LoginPayload(BaseModel):
    username: str
    password: str


class PasswordPayload(BaseModel):
    current_password: str
    new_password: str
    username: str | None = None


def valid_session(request: Request):
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return False
    expires = SESSIONS.get(sid)
    if not expires:
        return False
    if expires < time.time():
        SESSIONS.pop(sid, None)
        return False
    return True


def _client_key(request: Request):
    # Behind Nginx Proxy Manager the peer is the proxy; X-Real-IP / the first
    # X-Forwarded-For hop is the browser. Used only for login throttling.
    forwarded = (request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    peer = request.client.host if request.client else ""
    return forwarded or peer or "unknown"


def _recent_failures(key):
    now = time.time()
    attempts = [t for t in _login_failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    if attempts:
        _login_failures[key] = attempts
    else:
        _login_failures.pop(key, None)
    return attempts


def _is_https(request: Request):
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
    return proto == "https"


def _new_session(request: Request, response: Response):
    sid = secrets.token_urlsafe(32)
    now = time.time()
    for old_sid, expires in list(SESSIONS.items()):
        if expires < now:
            SESSIONS.pop(old_sid, None)
    SESSIONS[sid] = now + SESSION_TTL_SECONDS
    response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax", secure=_is_https(request), max_age=SESSION_TTL_SECONDS)
    return sid


_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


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
        result = await app_core.refresh_actress_works()
        if mark_scheduler:
            await app_core.scheduler_mark_run("actress_search")
        return result
    except Exception as exc:
        print(f"actress refresh error: {exc}")
        raise
    finally:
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
            # The code-search/download scheduler is handled by the Discord bot so
            # the settings page controls the same job as /check and the old 02:00
            # bot task. The web loop keeps actress-work refresh scheduling only.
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
    return HTMLResponse(INDEX_HTML)


@app.post("/api/auth/login")
async def api_login(payload: LoginPayload, request: Request, response: Response):
    key = _client_key(request)
    if len(_recent_failures(key)) >= LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="登录失败次数过多，请 15 分钟后再试")
    if not await app_core.verify_web_login(payload.username, payload.password):
        _login_failures.setdefault(key, []).append(time.time())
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
    result = await app_core.change_web_password(payload.current_password, payload.new_password, payload.username)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "密码修改失败"))
    # Log out every other session (e.g. a stolen cookie); keep this browser in.
    SESSIONS.clear()
    _new_session(request, response)
    return ok(result)


@app.get("/api/health")
async def api_health(_user=Depends(require_auth)):
    return ok(await app_core.health_summary())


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
async def api_delete_task(task_id: str, _user=Depends(require_auth)):
    return ok(await app_core.delete_task(task_id, True))


@app.post("/api/tasks/{task_id}/scrape")
async def api_scrape_task(task_id: str, payload: SettingsPayload | None = None, _user=Depends(require_auth)):
    data = payload.model_dump(exclude_none=True) if payload else {}
    try:
        return ok(await app_core.scrape_completed_task(task_id, data.get("scrape_output_path")))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/tasks/{task_id}/media/search")
async def api_media_search(task_id: str, payload: MediaSearchPayload, _user=Depends(require_auth)):
    try:
        return ok(await normal_media_service.search(app_core, task_id, payload.query, payload.kind, payload.year))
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
    return ok(await app_core.pause_task(task_id))


@app.post("/api/tasks/{task_id}/resume")
async def api_resume_task(task_id: str, _user=Depends(require_auth)):
    return ok(await app_core.resume_task(task_id))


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
    return ok(await app_core.push_resource_to_downloader(payload.link, payload.code, payload.download_client, payload.infohash))


@app.get("/api/watchlist/actresses")
async def api_actresses(_user=Depends(require_auth)):
    return ok(await app_core.get_actress_watchlist())


@app.post("/api/watchlist/actresses")
async def api_add_actress(payload: ActressPayload, _user=Depends(require_auth)):
    from bot import fetch_actress_works, format_work_line, normalize_actress_query
    name = payload.name.strip()
    canonical, works, matched_query, warning = await fetch_actress_works(name, limit=50)
    if warning:
        raise HTTPException(status_code=400, detail=warning)
    items = await app_core.get_actress_watchlist()
    for item in items:
        aliases = set(item.get("aliases", [])) | {item.get("name")}
        if canonical in aliases or normalize_actress_query(name) in aliases:
            latest = (app_core.latest_original_work(works) or {}).get("code") if works else item.get("latest_seen")
            item["latest_seen"] = item.get("latest_seen") or latest
            alias = normalize_actress_query(name)
            if alias not in item["aliases"]:
                item["aliases"].append(alias)
            await app_core.save_actress_watchlist(items)
            return ok({"added": False, "item": item, "message": f"{canonical} 已存在"})
    item = {"name": canonical, "aliases": sorted(set([canonical, normalize_actress_query(name), matched_query])), "latest_seen": (app_core.latest_original_work(works) or {}).get("code") if works else None, "last_works": works[:50] if works else []}
    items.append(item)
    await app_core.save_actress_watchlist(items)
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


@app.get("/api/actresses/{name}/works")
async def api_actress_works(name: str, since: str = "", count: int = 5, refresh: bool = False, _user=Depends(require_auth)):
    from bot import fetch_actress_works
    canonical = name
    matched_query = name
    works = []
    cache_hit = False
    try:
        requested_count = max(1, min(int(count or 5), 50))
    except Exception:
        requested_count = 5
    items = await app_core.get_actress_watchlist()
    matched_item = None
    for item in items:
        aliases = set(item.get("aliases") or []) | {item.get("name")}
        if name == item.get("name") or name in aliases:
            matched_item = item
            break
    if matched_item and not refresh:
        cached = matched_item.get("last_works") or []
        # Older cache entries were created with only 1-5 works. If the UI asks for
        # more than the cache holds, force a fresh fetch and expand last_works.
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
        if matched_item and works:
            matched_item["last_checked"] = int(time.time())
            matched_item["last_works"] = works[:50]
            matched_item.pop("last_error", None)
            await app_core._merge_actress_item(matched_item)
    settings = await app_core.get_settings()
    watched = set(await app_core.get_code_watchlist())
    filtered = app_core.filter_actress_works(works, since=since, count=count)
    codes = [w.get("code") for w in filtered]
    jellyfin_presence = await app_core.jellyfin_codes_presence(codes)
    download_presence = await app_core.download_codes_presence(codes)
    for work in filtered:
        code = str(work.get("code", "")).upper()
        work["in_watchlist"] = code in watched
        jf = jellyfin_presence.get(code) or {}
        work["in_jellyfin"] = bool(jf.get("in_jellyfin"))
        work["jellyfin_item_name"] = jf.get("item_name") or ""
        dl = download_presence.get(code) or {}
        work["downloading"] = bool(dl.get("downloading"))
        work["download_done"] = bool(dl.get("download_done"))
        work["download_status"] = dl.get("download_status") or ""
        work["download_task_name"] = dl.get("download_task_name") or ""
        if not settings.get("preview_images", True):
            work["image"] = ""
    return ok({"canonical": canonical, "matched_query": matched_query, "preview_images": settings.get("preview_images", True), "cache_hit": cache_hit, "works": filtered})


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
    target = _image_proxy_target(url)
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
                        nxt = _image_proxy_target(urljoin(current, location))
                        if not nxt:
                            raise HTTPException(status_code=502, detail="Image redirect to unsupported host")
                        current, referer = nxt[0], referer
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
    return Response(content=body, media_type=content_type, headers={"Cache-Control": "public, max-age=604800"})


@app.get("/api/settings")
async def api_get_settings(_user=Depends(require_auth)):
    return ok(await app_core.get_settings())


@app.post("/api/settings")
async def api_save_settings(payload: SettingsPayload, _user=Depends(require_auth)):
    return ok(await app_core.save_settings(payload.model_dump(exclude_none=True)))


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


@app.post("/api/clean")
async def api_clean(_user=Depends(require_auth)):
    return ok(await app_core.clean_junk_files())


LOGIN_HTML = r'''
<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>JavMaster Login</title>
<style>:root{color-scheme:dark;--bg:#0b1020;--panel:#121a2d;--muted:#92a0b8;--text:#e8eefc;--brand:#7c5cff;--danger:#ff5c7a;--line:#22304c}body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#0b1020,#131b33);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:var(--text)}.box{width:min(420px,calc(100vw - 36px));background:rgba(18,26,45,.94);border:1px solid var(--line);border-radius:20px;padding:28px;box-shadow:0 20px 50px #0007}h1{margin:0 0 6px}.muted{color:var(--muted);margin-bottom:22px}label{display:block;margin:14px 0 6px}input{width:100%;box-sizing:border-box;background:#0d1427;color:var(--text);border:1px solid var(--line);border-radius:12px;padding:12px;font-size:16px}button{width:100%;margin-top:20px;background:var(--brand);color:#fff;border:0;border-radius:12px;padding:12px;font-weight:800;font-size:16px;cursor:pointer}.err{color:var(--danger);min-height:22px;margin-top:12px}</style></head>
<body><form class="box" id="loginForm"><h1>JavMaster</h1><div class="muted">网页登录</div><label>账号</label><input id="username" autocomplete="username" value="admin"><label>密码</label><input id="password" type="password" autocomplete="current-password" autofocus><button id="btn">登录</button><div id="err" class="err"></div></form>
<script>document.getElementById('loginForm').addEventListener('submit',async e=>{e.preventDefault();const btn=document.getElementById('btn'),err=document.getElementById('err');btn.disabled=true;err.textContent='';try{const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:username.value,password:password.value})});if(!r.ok)throw new Error((await r.json()).detail||'登录失败');location.href='/'}catch(ex){err.textContent=ex.message}finally{btn.disabled=false}});</script></body></html>
'''

INDEX_HTML = r'''
<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>JavMaster</title>
<style>:root{color-scheme:dark;--bg:#0b1020;--panel:#121a2d;--muted:#92a0b8;--text:#e8eefc;--brand:#7c5cff;--danger:#ff5c7a;--ok:#35d49a;--warn:#ffd166;--line:#22304c}body{margin:0;background:linear-gradient(135deg,#0b1020,#131b33);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:var(--text)}header{padding:22px 28px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center}.wrap{padding:20px;max-width:1500px;margin:0 auto}.tabs{display:flex;gap:8px;flex-wrap:wrap}.tab{background:#18223b}.tab.active{background:var(--brand)}.subtabs{display:flex;gap:8px;flex-wrap:wrap}.subtab{background:#263553}.subtab.active{background:var(--brand)}.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}.card{background:rgba(18,26,45,.92);border:1px solid var(--line);border-radius:16px;padding:16px;box-shadow:0 10px 30px #0004}.num{font-size:30px;font-weight:800}.section{margin-top:18px}.two{display:grid;grid-template-columns:330px 1fr;gap:14px}.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}button,a.subtab{background:var(--brand);color:#fff;border:0;border-radius:10px;padding:9px 13px;font-weight:700;cursor:pointer}a.subtab{display:inline-flex;align-items:center;font:700 13px Arial,sans-serif}button.danger{background:var(--danger)}button.secondary{background:#263553}input,select{background:#0d1427;color:var(--text);border:1px solid var(--line);border-radius:10px;padding:10px}table{width:100%;border-collapse:collapse}th,td{border-bottom:1px solid var(--line);padding:10px;text-align:left;vertical-align:top}th{color:var(--muted);font-size:12px}.sortBtn{background:transparent;color:var(--muted);border:1px solid var(--line);border-radius:8px;padding:4px 8px;font-size:12px}.sortBtn.active{color:#fff;border-color:var(--brand);background:#263553}.name{max-width:650px;word-break:break-all}.pill{display:inline-block;padding:2px 8px;border-radius:999px;background:#22304c;color:#cbd7f2;font-size:12px;margin:3px}.hot{border-color:var(--ok)!important;box-shadow:0 0 0 1px #35d49a55}.warn{color:var(--warn)}.ok{color:var(--ok)}.muted{color:var(--muted)}pre{white-space:pre-wrap;background:#081022;border:1px solid var(--line);padding:12px;border-radius:12px;max-height:320px;overflow:auto}.codeItem{padding:10px;border:1px solid var(--line);border-radius:12px;margin-bottom:8px;cursor:pointer}.codeItem.active{background:#263553}.page{display:none}.page.active{display:block}.spinner{display:inline-block;width:14px;height:14px;border:2px solid #ffffff55;border-top-color:#fff;border-radius:50%;animation:spin .8s linear infinite;vertical-align:-2px;margin-right:6px}.statusLine{margin-top:8px;min-height:20px}.busy{opacity:.75;cursor:wait}.workCard{display:grid;grid-template-columns:120px 1fr;gap:12px;margin-bottom:10px}.workCard.noCover{grid-template-columns:1fr}.workCover{width:120px;height:170px;aspect-ratio:120/170;object-fit:cover;object-position:100% 50%;border-radius:10px;border:1px solid var(--line);background:#081022}.refreshed{animation:refreshGlow 1.6s ease-in-out 2}.newWork{border-color:var(--warn)!important;box-shadow:0 0 0 1px #ffd16688,0 0 26px #ffd16633}.newBadge{background:linear-gradient(135deg,#ffd166,#ff7a90);color:#1b1020;font-weight:900;animation:badgePulse 1.1s ease-in-out infinite}@keyframes refreshGlow{0%{transform:translateY(0);box-shadow:0 0 0 #7c5cff00}35%{transform:translateY(-2px);box-shadow:0 0 0 2px #7c5cff88,0 0 28px #7c5cff55}100%{transform:translateY(0);box-shadow:0 0 0 #7c5cff00}}@keyframes badgePulse{50%{filter:brightness(1.35);transform:scale(1.04)}}.workCover.empty{display:none}.addedBtn{background:#2f405f!important;color:#9fb0d1!important;cursor:not-allowed}.supportGrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:18px;align-items:start}.supportBox{background:#0d1427;border:1px solid var(--line);border-radius:14px;padding:14px}.supportQr{width:min(260px,100%);border-radius:14px;border:1px solid var(--line);background:#fff;padding:8px;box-sizing:border-box}.supportQrWide{width:min(220px,100%)}#mediaScrapeDialog{width:min(900px,calc(100vw - 48px));max-height:85vh;overflow:auto;background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:16px;padding:20px}#mediaScrapeDialog::backdrop{background:#000a}#mediaScrapeDialog fieldset{border:1px solid var(--line);border-radius:10px;margin:16px 0;padding:12px}#mediaScrapeDialog .mediaCandidate{display:block;width:100%;text-align:left;margin:8px 0;overflow-wrap:anywhere}#mediaScrapeDialog .mediaPath{overflow-wrap:anywhere;white-space:pre-wrap}#mediaScrapeDialog button:disabled{opacity:.5;cursor:not-allowed}#mediaQuery{flex:1;min-width:160px}#mediaYear{width:100px}@keyframes spin{to{transform:rotate(360deg)}}@media(max-width:900px){.grid,.two{grid-template-columns:1fr}.wrap{padding:14px}}</style></head>
<body><header><div><h1>JavMaster</h1><div class="muted" data-i18n="subtitle">搜打撤！找演员->找片->下片->刮削整理资源 只需要这一个站点</div></div><div class="tabs"><button class="tab active" onclick="showTab('home')" data-i18n="home">主页</button><button class="tab" onclick="showTab('downloads')" data-i18n="downloads">下载</button><button class="tab" onclick="showTab('codes')" data-i18n="codes">番号</button><button class="tab" onclick="showTab('actresses')" data-i18n="actresses">女优</button><button class="tab" onclick="showTab('support')" data-i18n="contactSponsor">联系作者/打赏</button><button class="tab" onclick="showTab('settings')" data-i18n="settings">设置</button></div></header>
<div class="wrap">
<section id="home" class="page active"><div class="grid" id="cards"></div><div class="section card"><h2 data-i18n="updates">资源更新提示</h2><div id="updates"></div></div></section>
<section id="support" class="page"><div class="card"><h2 data-i18n="contactSponsor">联系作者 / 打赏</h2><p class="muted" data-i18n="supportIntro">欢迎通过 Telegram 联系作者；如果 JavMaster 对你有帮助，也欢迎随缘打赏支持项目继续维护。</p><div class="supportGrid section"><div class="supportBox"><h3 data-i18n="telegramContact">Telegram 联系方式</h3><img class="supportQr" src="/assets/tele.png" alt="Telegram 联系方式"></div><div class="supportBox"><h3 data-i18n="sponsorRequest">求赞助</h3><p data-i18n="sponsorText1">这个项目为本人使用 AI 制作，token 消耗巨大，请求路过的大哥大姐行行好。</p><p class="muted" data-i18n="sponsorText2">如果 JavMaster 对你有帮助，欢迎随缘赞助。二维码中的个人头像 / ID 信息已做遮挡处理。</p></div></div><div class="supportGrid section"><div class="supportBox"><h3 data-i18n="wechatSponsor">微信赞助</h3><img class="supportQr supportQrWide" src="/assets/sponsor/sponsor-wechat.png" alt="微信赞助二维码"></div><div class="supportBox"><h3 data-i18n="alipaySponsor">支付宝赞助</h3><img class="supportQr supportQrWide" src="/assets/sponsor/sponsor-alipay.png" alt="支付宝赞助二维码"></div><div class="supportBox"><h3 data-i18n="paypalSponsor">PayPal Tip Jar</h3><img class="supportQr supportQrWide" src="/assets/sponsor/sponsor-paypal.png" alt="PayPal tip jar QR code"></div></div></div></section>
<section id="downloads" class="page"><div class="card"><div class="row" style="justify-content:space-between"><div class="subtabs"><button id="downloadsRunningTab" class="subtab active" onclick="showDownloadsPage('running')" data-i18n="downloading">正在下载</button><button id="downloadsDoneTab" class="subtab" onclick="showDownloadsPage('done')" data-i18n="completedDownloads">下载完成</button><a id="openDownloaderBtn" class="subtab" role="button" style="text-decoration:none" href="/api/downloader/open" target="_blank" rel="noopener noreferrer" data-i18n="openDownloader">打开下载器</a></div><div class="row"><button id="scrapeAllDoneBtn" class="secondary" style="display:none" onclick="scrapeAllDoneTasks()" data-i18n="scrapeAll">刮削全部 JAV</button><button id="clearDoneBtn" class="danger" style="display:none" onclick="clearDoneTasks()" data-i18n="clearCompletedDownloads">清空下载完成列表</button></div></div><div id="downloadsRunningPane" class="downloadPane"><div id="running"></div></div><div id="downloadsDonePane" class="downloadPane" style="display:none"><div class="row" style="margin:12px 0"><span class="muted">刮削目标</span><input id="doneScrapeOutputPath" style="min-width:360px" value="/downloads/JAV_Sorted"><span id="scrapeStatus" class="muted"></span></div><div id="done"></div></div></div></section>
<section id="codes" class="page"><div class="two"><div class="card"><h2 data-i18n="codeWatchlist">番号列表</h2><div class="row"><input id="codesInput" placeholder="IENF-424 FSTU-029"><button id="addCodesBtn" onclick="addCodes()" data-i18n="add">添加</button></div><button id="refreshCodesBtn" class="secondary" style="margin-top:10px" onclick="refreshCodes()" data-i18n="searchAll">搜索全部</button><div id="codeStatus" class="statusLine muted"></div><div id="codeList" style="margin-top:12px"></div></div><div class="card"><h2><span id="selectedCode">-</span> <span data-i18n="resources">资源</span></h2><div class="row"><input id="minGb" type="number" step="0.1" placeholder="Min GB"><input id="maxGb" type="number" step="0.1" placeholder="Max GB"><input id="kw" placeholder="keyword"><button onclick="loadResources()" data-i18n="filter">筛选</button></div><div id="resources" style="margin-top:12px"></div></div></div></section>
<section id="actresses" class="page"><div class="two"><div class="card"><div class="row" style="justify-content:space-between"><h2 data-i18n="actressWatchlist">女优列表</h2><button id="refreshActressesBtn" class="secondary" onclick="refreshActresses()" data-i18n="refreshWorks">更新作品</button></div><div class="row"><input id="actressInput" placeholder="星宮一花"><button onclick="addActress()" data-i18n="add">添加</button></div><div id="actressStatus" class="statusLine muted"></div><div id="actressList" style="margin-top:12px"></div></div><div class="card"><h2><span id="selectedActress">-</span> <span data-i18n="works">作品</span></h2><div class="row"><input id="since" type="date"><input id="workCount" type="number" min="1" max="50" value="5"><button onclick="loadWorks()" data-i18n="filter">筛选</button></div><div id="works" style="margin-top:12px"></div></div></div></section>
<section id="settings" class="page"><div class="card"><h2 data-i18n="settings">设置</h2><div class="row"><label data-i18n="language">语言</label><select id="language"><option value="zh">中文</option><option value="en">English</option></select></div><hr><h3>Discord Bot</h3><div class="row"><label><input id="discordEnabled" type="checkbox"> Discord Bot</label><input id="botToken" style="min-width:420px" type="password" placeholder="Bot token (leave blank to keep current)"></div><hr><h3>自动搜索番号</h3><div class="row"><label><input id="codeSearchEnabled" type="checkbox"> 启用自动搜索番号</label><select id="codeSearchMode" onchange="updateScheduleVisibility()"><option value="interval">间隔运行</option><option value="daily">每天定时</option></select><span id="codeIntervalGroup" class="row" style="display:inline-flex"><input id="codeIntervalHours" type="number" min="1" step="1" value="6"><span class="muted">小时</span></span><span id="codeDailyGroup" class="row" style="display:none"><span class="muted">每天运行时间</span><input id="codeDailyTime" type="time" value="09:00"></span></div><hr><h3>自动更新女优作品</h3><div class="row"><label><input id="actressSearchEnabled" type="checkbox"> 启用自动更新女优作品</label><select id="actressSearchMode" onchange="updateScheduleVisibility()"><option value="interval">间隔运行</option><option value="daily">每天定时</option></select><span id="actressIntervalGroup" class="row" style="display:inline-flex"><input id="actressIntervalHours" type="number" min="1" step="1" value="12"><span class="muted">小时</span></span><span id="actressDailyGroup" class="row" style="display:none"><span class="muted">每天运行时间</span><input id="actressDailyTime" type="time" value="09:30"></span></div><hr><h3>下载器连接</h3><div class="row"><label>下载器</label><select id="downloadClient"><option value="gopeed">Gopeed</option><option value="qbittorrent">qBittorrent</option><option value="aria2">Aria2</option></select><span class="muted">推送资源和下载列表会使用当前选择的下载器</span></div><div id="gopeedSettingsPanel" class="card section"><h3>Gopeed 连接</h3><div class="row"><input id="gopeedUrl" style="min-width:360px" placeholder="Gopeed API，例如 http://192.168.8.88:9999/api/v1"><input id="gopeedUsername" placeholder="用户名（可选）"><input id="gopeedToken" type="password" placeholder="API Token，留空保持不变"><button class="secondary" onclick="testGopeed()">测试 Gopeed</button></div><div class="row"><label for="gopeedWebuiUrl" data-i18n="webuiUrl">网页端地址</label><input id="gopeedWebuiUrl" type="url" style="min-width:360px" placeholder="https://..."><span class="muted" data-i18n="webuiOptional">可选；留空使用连接地址，外网访问可填写反代地址</span></div><div class="row"><input id="gopeedDownloadPath" style="min-width:420px" placeholder="Gopeed 默认下载地址，例如 /app/Downloads/video"><span class="muted">Gopeed 容器内路径</span></div><div class="muted" id="gopeedTokenHint"></div><div class="statusLine muted" id="gopeedTestStatus"></div></div><div id="qbittorrentSettingsPanel" class="card section"><h3>qBittorrent 连接</h3><div class="row"><input id="qbittorrentUrl" style="min-width:360px" placeholder="qBittorrent WebUI，例如 http://192.168.8.88:8080"><input id="qbittorrentUsername" placeholder="用户名"><input id="qbittorrentPassword" type="password" placeholder="密码，留空保持不变"><button class="secondary" onclick="testQbittorrent()">测试 qBittorrent</button></div><div class="row"><label for="qbittorrentWebuiUrl" data-i18n="webuiUrl">网页端地址</label><input id="qbittorrentWebuiUrl" type="url" style="min-width:360px" placeholder="https://..."><span class="muted" data-i18n="webuiOptional">可选；留空使用连接地址，外网访问可填写反代地址</span></div><div class="row"><input id="qbittorrentDownloadPath" style="min-width:420px" placeholder="qBittorrent 保存路径，例如 /downloads"><span class="muted">qBittorrent 容器内路径</span></div><div class="muted" id="qbittorrentPasswordHint"></div><div class="statusLine muted" id="qbittorrentTestStatus"></div></div><div id="aria2SettingsPanel" class="card section"><h3>Aria2 连接</h3><div class="row"><input id="aria2Url" style="min-width:360px" placeholder="Aria2 JSON-RPC，例如 http://192.168.8.88:6800/jsonrpc"><input id="aria2Secret" type="password" placeholder="RPC Secret，留空保持不变"><button class="secondary" onclick="testAria2()">测试 Aria2</button></div><div class="row"><label for="aria2WebuiUrl" data-i18n="webuiUrl">网页端地址</label><input id="aria2WebuiUrl" type="url" style="min-width:360px" placeholder="https://..."><span class="muted" data-i18n="webuiAria2">填写 AriaNg 等网页端地址，不能填写 JSON-RPC 地址</span></div><div class="row"><input id="aria2DownloadPath" style="min-width:420px" placeholder="Aria2 保存路径，例如 /downloads"><span class="muted">Aria2 容器/主机路径</span></div><div class="muted" id="aria2SecretHint"></div><div class="statusLine muted" id="aria2TestStatus"></div></div><hr><h3>Jellyfin 连接</h3><div class="row"><label><input id="jellyfinEnabled" type="checkbox"> 启用 Jellyfin 库检查</label><input id="jellyfinUrl" style="min-width:360px" placeholder="Jellyfin URL，例如 http://192.168.8.88:8096"><input id="jellyfinApiKey" type="password" placeholder="API Key，留空保持不变"><button class="secondary" onclick="testJellyfin()">测试 Jellyfin</button></div><div class="muted" id="jellyfinApiKeyHint"></div><div class="statusLine muted" id="jellyfinTestStatus"></div><hr><h3 data-i18n="normalMediaSettings">普通影视刮削</h3><div class="row"><label for="showsOutputPath" data-i18n="showsOutputPath">剧集输出目录</label><input id="showsOutputPath" value="/shows" style="min-width:260px"><label for="moviesOutputPath" data-i18n="moviesOutputPath">电影输出目录</label><input id="moviesOutputPath" value="/movies" style="min-width:260px"></div><p class="muted" data-i18n="normalMediaSettingsNote">同一剧集的多集文件归入同一剧集目录；校验成功后移动源文件，只保留整理后的一份。</p><hr><h3>刮削设置</h3><div class="row"><input id="scrapeOutputPath" style="min-width:420px" placeholder="刮削输出目录，例如 /downloads/JAV_Sorted"><label><input id="scrapeRemoveTaskAfterSuccess" type="checkbox"> 刮削成功后从下载完成列表删除任务</label></div><hr><div class="row"><label><input id="previewImages" type="checkbox"> <span data-i18n="previewImages">女优作品显示预览图片</span></label><label><input id="autoRemoveCodeAfterPush" type="checkbox"> <span data-i18n="autoRemoveCodeAfterPush">番号推送完成后自动从番号列表删除</span></label><label><input id="downloadCompletionNotifyEnabled" type="checkbox"> <span data-i18n="downloadCompletionNotifyEnabled">下载完成后 Discord 播报</span></label></div><button onclick="saveSettings()" data-i18n="save">保存</button><p class="muted" data-i18n="restartNote">Discord Token / Bot 开关需要重启容器后生效。</p></div><div class="section card"><h2 data-i18n="changePassword">修改网页登录密码</h2><div class="row"><input id="currentPassword" type="password" placeholder="当前密码"><input id="newPassword" type="password" placeholder="新密码，至少 6 位"><button onclick="changePassword()" data-i18n="changePassword">修改密码</button></div><p class="muted" data-i18n="passwordNote">默认账号 admin，默认密码 123456。修改后请用新密码重新登录。</p></div><div class="section card"><h2 data-i18n="maintenance">维护</h2><button onclick="manualCheck()">Check</button> <button onclick="refreshActresses()">刷新女优作品</button> <button onclick="logout()" data-i18n="logout">退出登录</button> <button class="danger" onclick="cleanJunk()" data-i18n="clean">清理垃圾文件</button><pre id="log">Ready.</pre></div></section>
</div>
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
<script>
let selectedCode=null, selectedActress=null, selectedDownloadPage='running', lang='zh', currentDownloadClient='gopeed';
let resourceSort={key:null,dir:'desc'};
const T={zh:{subtitle:'搜打撤！找演员->找片->下片->刮削整理资源 只需要这一个站点',home:'主页',downloads:'下载',codes:'番号',actresses:'女优',settings:'设置',contactSponsor:'联系作者/打赏',supportIntro:'欢迎通过 Telegram 联系作者；如果 JavMaster 对你有帮助，也欢迎随缘打赏支持项目继续维护。',telegramContact:'Telegram 联系方式',sponsorRequest:'求赞助',sponsorText1:'这个项目为本人使用 AI 制作，token 消耗巨大，请求路过的大哥大姐行行好。',sponsorText2:'如果 JavMaster 对你有帮助，欢迎随缘赞助。二维码中的个人头像 / ID 信息已做遮挡处理。',wechatSponsor:'微信赞助',alipaySponsor:'支付宝赞助',paypalSponsor:'PayPal Tip Jar',updates:'资源更新提示',runningDownloads:'正在下载',downloading:'正在下载',completedDownloads:'下载完成',openDownloader:'打开下载器',webuiUrl:'网页端地址',webuiOptional:'可选；留空使用连接地址，外网访问可填写反代地址',webuiAria2:'填写 AriaNg 等网页端地址，不能填写 JSON-RPC 地址',scrapeAll:'刮削全部 JAV',confirmScrapeAll:'确定按顺序刮削已识别的 JAV 下载完成任务？普通影视和未知类型将跳过。',noCompletedToScrape:'没有可刮削的下载完成任务',clearCompletedDownloads:'清空下载完成列表',confirmClearCompletedDownloads:'确定清空下载完成列表？不会删除任何文件。',clearDoneDone:'下载完成列表已清空',noTasks:'No tasks.',refresh:'刷新',codeWatchlist:'番号列表',add:'添加',searchAll:'搜索全部',resources:'资源',filter:'筛选',actressWatchlist:'女优列表',works:'作品',language:'语言',autoSearch:'自动运行番号搜索',save:'保存',restartNote:'Discord Token / Bot 开关需要重启容器后生效。',maintenance:'维护',clean:'清理垃圾文件',push:'推送下载',remove:'删除',searching:'搜索中...',adding:'添加中...',searchDone:'搜索完成',addDone:'已添加，列表已更新',changePassword:'修改网页登录密码',passwordNote:'默认账号 admin，默认密码 123456。修改后请用新密码重新登录。',logout:'退出登录',passwordChanged:'密码已修改，请重新登录',previewImages:'女优作品显示预览图片',addToWatchlist:'添加到番号列表',added:'已添加',addingCode:'添加中...',refreshWorks:'更新作品',updatingWorks:'更新作品中...',updateWorksDone:'作品更新完成',pushQueued:'推送中，正在等待下载器任务出现...',pushDone:'推送完成，下载器已出现该番号任务',pushTimeout:'已发送推送，但暂未在下载器任务列表看到该番号',autoRemoveCodeAfterPush:'番号推送完成后自动从番号列表删除',downloadCompletionNotifyEnabled:'下载完成后 Discord 播报'},en:{subtitle:'Web GUI + Discord Bot Console',home:'Home',downloads:'Downloads',codes:'Codes',actresses:'Actresses',settings:'Settings',contactSponsor:'Contact / Sponsor',supportIntro:'Contact the author on Telegram. If JavMaster has been useful to you, sponsorship is also welcome and helps keep the project maintained.',telegramContact:'Telegram contact',sponsorRequest:'Sponsorship',sponsorText1:'This project was built by me with the help of AI, and the token usage has been huge. If you happen to pass by and feel generous, any support would be greatly appreciated.',sponsorText2:'If JavMaster is useful to you, feel free to sponsor the project. Personal avatar / ID details in the QR images have been masked.',wechatSponsor:'WeChat sponsor',alipaySponsor:'Alipay sponsor',paypalSponsor:'PayPal Tip Jar',updates:'Resource Updates',runningDownloads:'Downloading',downloading:'Downloading',completedDownloads:'Completed Downloads',openDownloader:'Open downloader',webuiUrl:'Web UI URL',webuiOptional:'Optional; uses the connection URL when empty. Set a public URL for remote access.',webuiAria2:'Enter an AriaNg or other Web UI URL, not the JSON-RPC endpoint.',scrapeAll:'Scrape all JAV',confirmScrapeAll:'Scrape identified completed JAV tasks sequentially? TV/movie and unknown tasks will be skipped.',noCompletedToScrape:'No completed downloads to scrape',clearCompletedDownloads:'Clear completed list',confirmClearCompletedDownloads:'Clear the completed downloads list? No files will be deleted.',clearDoneDone:'Completed downloads list cleared',noTasks:'No tasks.',refresh:'Refresh',codeWatchlist:'Code Watchlist',add:'Add',searchAll:'Search All',resources:'Resources',filter:'Filter',actressWatchlist:'Actress Watchlist',works:'Works',language:'Language',autoSearch:'Auto code search',save:'Save',restartNote:'Discord token / bot toggle requires container restart.',maintenance:'Maintenance',clean:'Clean junk',push:'Push',remove:'Remove',searching:'Searching...',adding:'Adding...',searchDone:'Search complete',addDone:'Added. List updated.',changePassword:'Change web login password',passwordNote:'Default username is admin and default password is 123456. Log in again after changing it.',logout:'Log out',passwordChanged:'Password changed. Please log in again.',previewImages:'Show preview images for actress works',addToWatchlist:'Add to watchlist',added:'Added',addingCode:'Adding...',refreshWorks:'Update works',updatingWorks:'Updating works...',updateWorksDone:'Works update complete',pushQueued:'Pushing and waiting for the downloader task...',pushDone:'Push complete. Matching downloader task detected.',pushTimeout:'Push sent, but no matching downloader task appeared yet.',autoRemoveCodeAfterPush:'Auto-remove code from watchlist after push completes',downloadCompletionNotifyEnabled:'Notify Discord when downloads complete'}};
Object.assign(T.zh,{normalMediaSettings:'普通影视刮削',showsOutputPath:'剧集输出目录',moviesOutputPath:'电影输出目录',normalMediaSettingsNote:'同一剧集的多集文件归入同一剧集目录；校验成功后移动源文件，只保留整理后的一份。',mediaScrape:'影视刮削',mediaClose:'关闭',mediaPreserveNote:'成功校验后移动影片和字幕，只保留目标目录中的一份；原下载路径不能继续做种。关闭窗口不会取消后台任务。',mediaKind:'类型',mediaAuto:'自动识别',mediaTV:'剧集',mediaMovie:'电影',mediaTitle:'标题',mediaYear:'年份（可选）',mediaSearch:'搜索元数据',mediaCandidates:'选择元数据',mediaApply:'开始刮削并移动',mediaConfirmMove:'确认移动这些影片和字幕？目标完整校验后会删除对应源文件，只保留整理后的一份。原路径将不能继续做种。',mediaNoCandidates:'未找到匹配项，请修改标题、类型或年份后重试。',mediaFiles:'文件数',mediaDestination:'目标目录',mediaSkipped:'跳过',mediaPreviewing:'正在生成预览…',mediaReconnecting:'连接中断，正在恢复已提交任务的结果；请勿重复创建任务。',mediaRunning:'正在后台刮削…',mediaDone:'刮削并移动完成（仅保留目标影片）',mediaError:'刮削失败',mediaYearError:'请输入整数年份',mediaPreviewReady:'请核对目标目录和文件列表，然后确认开始。',mediaUnsafe:'预览未明确确认移动规则，不能开始；请重新预览。'});
Object.assign(T.en,{normalMediaSettings:'TV / Movie scraping',showsOutputPath:'TV output directory',moviesOutputPath:'Movie output directory',normalMediaSettingsNote:'Episodes of one series share one folder. Verified videos/subtitles are moved, retaining only the organized library copy.',mediaScrape:'TV / Movie scrape',mediaClose:'Close',mediaPreserveNote:'Videos and subtitles are moved after verification; only the library copy remains. The old path can no longer seed. Closing this dialog does not cancel background jobs.',mediaKind:'Type',mediaAuto:'Auto',mediaTV:'TV series',mediaMovie:'Movie',mediaTitle:'Title',mediaYear:'Year (optional)',mediaSearch:'Search metadata',mediaCandidates:'Select metadata',mediaApply:'Scrape and move',mediaConfirmMove:'Move these videos and subtitles? After destination verification, the corresponding source files will be removed. Only the library copy remains; the original path can no longer seed.',mediaNoCandidates:'No matches. Edit the title, type or year and try again.',mediaFiles:'File count',mediaDestination:'Destination',mediaSkipped:'Skipped',mediaPreviewing:'Preparing preview…',mediaReconnecting:'Connection interrupted; recovering the submitted move result. Do not create another job.',mediaRunning:'Scraping in background…',mediaDone:'Scrape and move complete (library copy only)',mediaError:'Scrape failed',mediaYearError:'Enter an integer year',mediaPreviewReady:'Check the destination and file list, then confirm to start.',mediaUnsafe:'Preview does not confirm verified move semantics; preview again.'});
function tr(k){return (T[lang]||T.zh)[k]||k} function applyLang(){document.querySelectorAll('[data-i18n]').forEach(e=>e.textContent=tr(e.dataset.i18n));document.documentElement.lang=lang==='zh'?'zh-CN':'en'}
async function api(url,opts={}){const r=await fetch(url,{headers:{'Content-Type':'application/json'},...opts});if(r.status===401){location.href='/';throw new Error('Login required')}if(!r.ok){const error=new Error(await r.text());error.status=r.status;throw error}return await r.json()}function esc(s){return String(s??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]))}function coverSrc(u){const b=btoa(String.fromCharCode(...new TextEncoder().encode(String(u))));return '/api/cover/v2/'+b.replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'')}function jsArg(v){return esc(JSON.stringify(String(v??'')))}function safeUrl(u){const s=String(u??'').trim();return /^https?:\/\//i.test(s)?s:'#'}function log(x){document.getElementById('log').textContent=typeof x==='string'?x:JSON.stringify(x,null,2)}
function showTab(id){document.querySelectorAll('.page').forEach(p=>p.classList.toggle('active',p.id===id));document.querySelectorAll('.tab').forEach(b=>b.classList.remove('active'));event.target.classList.add('active'); if(id==='downloads')loadDownloads(); if(id==='codes')loadCodes(); if(id==='actresses')loadActresses(); if(id==='settings')loadSettings(); if(id==='home')loadHealth();}
function markUpdatesSeenIfHome(count){if(!count)return;const home=document.getElementById('home');if(!home?.classList.contains('active'))return;setTimeout(async()=>{if(!document.getElementById('home')?.classList.contains('active'))return;try{await api('/api/updates/seen',{method:'POST'})}catch(e){console.warn('mark updates seen failed',e)}},2000)}
function markActressUpdateSeenFor(name){if(!name)return;setTimeout(async()=>{if(!document.getElementById('actresses')?.classList.contains('active'))return;if(selectedActress!==name)return;try{const res=await api('/api/watchlist/actresses/seen',{method:'POST',body:JSON.stringify({name})});if(res.data?.cleared){await loadActresses();await loadHealth()}}catch(e){console.warn('mark actress update seen failed',e)}},2000)}
async function loadHealth(){const {data}=await api('/api/health');lang=data.settings?.language||lang;applyLang();const g=data.gopeed||{};const client=g.client||data.settings?.download_client||'gopeed';currentDownloadClient=client;const label={gopeed:'Gopeed',qbittorrent:'qBittorrent',aria2:'Aria2'}[client]||client;const detail=g.downloadDir||g.configured_download_path||g.url||g.version?.version||g.version||g.error||g.message||'';document.getElementById('cards').innerHTML=`<div class="card"><div class="muted">当前下载器 / Downloader</div><div class="num ${g.ok?'ok':'warn'}">${esc(label)} ${g.ok?'OK':'ERR'}</div><div class="muted">${esc(detail)}</div></div><div class="card"><div class="muted">${tr('downloads')}</div><div class="num">${data.running_count}</div></div><div class="card"><div class="muted">${tr('codes')}</div><div class="num">${data.code_watchlist_count}</div></div><div class="card"><div class="muted">${tr('actresses')}</div><div class="num">${data.actress_watchlist_count}</div></div>`;const codeUpdates=(data.updates||[]).map(u=>`<div class="pill warn">番号 ${esc(u.code)} +${u.count}: ${esc(u.latest?.title||'')}</div>`);const actressUpdates=(data.actress_updates||[]).map(u=>`<div class="pill newBadge">女优 ${esc(u.name)}: ${esc(u.old)} → ${esc(u.latest)}</div>`);const allUpdates=codeUpdates.concat(actressUpdates);document.getElementById('updates').innerHTML=allUpdates.join('')||'<span class="muted">No updates</span>';markUpdatesSeenIfHome(allUpdates.length)}
function isPausedTaskStatus(st){return /pause|paused|stopped/i.test(String(st||''))}
function taskTable(rows,page='running'){if(!rows.length)return `<p class="muted">${tr('noTasks')}</p>`;return `<table><thead><tr><th>任务名</th><th>进度</th><th>速度</th><th>Peers</th><th>状态</th><th></th></tr></thead><tbody>`+rows.map(t=>{const st=String(t.status||'');const id=String(t.id||'');const paused=isPausedTaskStatus(st);const action=paused?'resume':'pause';const label=paused?'开始':'暂停';const mediaLabel=t.media_type==='jav'?'JAV':t.media_type==='tv_movie'?(lang==='zh'?'普通影视（剧集/电影）':'TV / Movie'):(lang==='zh'?'未知':'Unknown');const mediaColor=t.media_type==='jav'?'#a78bfa':t.media_type==='tv_movie'?'#38bdf8':'#94a3b8';const ctl=page==='done'?(t.media_type==='tv_movie'?`<button class="secondary" onclick='openMediaScrape(${esc(JSON.stringify(id))})'>${lang==='zh'?'影视刮削':'TV / Movie scrape'}</button> `:t.media_type==='jav'&&t.jav_scrape_eligible===true?`<button class="secondary" onclick='scrapeTask(${esc(JSON.stringify(id))},this)'>JAV 刮削</button> `:''):`<button class="secondary" onclick='controlTask(${esc(JSON.stringify(id))},${JSON.stringify(action)},this)'>${label}</button> `;return `<tr><td class="name">${esc(t.short_name)} <span class="pill" style="color:${mediaColor}" title="${esc(t.media_type_reason||mediaLabel)}">${mediaLabel}</span></td><td>${t.progress_text}</td><td>↓ ${t.download_speed_text}<br>↑ ${t.upload_speed_text}</td><td><span class="pill">${t.active_peers}/${t.total_peers}</span></td><td><span class="pill">${esc(st)}</span></td><td>${ctl}<button class="danger" onclick='deleteTask(${esc(JSON.stringify(id))})'>${tr('remove')}</button></td></tr>`}).join('')+'</tbody></table>'}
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
mediaElement('mediaScrapeDialog').addEventListener('close',()=>{if(!mediaElement('mediaScrapeDialog').open){stopMediaPolling(mediaView);mediaView=null}});
mediaElement('mediaScrapeDialog').addEventListener('cancel',event=>{event.preventDefault();closeMediaScrape()});
async function openMediaScrape(taskId){
 stopMediaPolling(mediaView);
 const view={taskId:String(taskId),busy:false,searchToken:null,preview:null,timer:null};mediaView=view;
 ['mediaCandidates','mediaPreview'].forEach(id=>mediaElement(id).innerHTML='');
 mediaElement('mediaJobResult').textContent='';mediaElement('mediaJobResult').hidden=true;
 mediaElement('mediaStatus').textContent='';mediaElement('mediaQuery').value='';mediaElement('mediaYear').value='';mediaElement('mediaKind').value='auto';
 const dialog=mediaElement('mediaScrapeDialog');if(!dialog.open)dialog.showModal();mediaBusy(view);
 const job=mediaJobs.get(view.taskId);
 if(job){
  if(job.preview){view.preview=job.preview;renderMediaPreview(job.preview)}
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
  view.searchToken=data.search_token;view.candidates=data.candidates||[];
  mediaElement('mediaQuery').value=data.query?.title||'';mediaElement('mediaKind').value=data.query?.kind||'auto';mediaElement('mediaYear').value=String(data.query?.year??'');
  mediaElement('mediaCandidates').innerHTML=view.candidates.map((candidate,index)=>`<button type="button" class="secondary mediaCandidate" onclick="previewMediaScrape(${index})"><strong>${esc(candidate.Name)}</strong> (${esc(candidate.ProductionYear??'—')})<br><span>${esc(Object.entries(candidate.ProviderIds||{}).map(([provider,id])=>`${provider}: ${id}`).join(' · '))}</span><br><span class="muted">${esc(candidate.Overview||'')}</span></button>`).join('')||`<p>${esc(tr('mediaNoCandidates'))}</p>`;
  mediaElement('mediaStatus').textContent=`${tr('mediaFiles')}: ${data.file_count??0}`;
 }catch(error){if(mediaCurrent(view))mediaElement('mediaStatus').textContent=error.message}
 finally{if(mediaCurrent(view)){view.busy=false;mediaBusy(view)}}
}
function renderMediaPreview(data){
 const files=data.files||[],skipped=data.skipped||[];
 mediaElement('mediaPreview').innerHTML=`<h3>${esc(data.title)} · ${esc(data.kind==='tv'?tr('mediaTV'):tr('mediaMovie'))}</h3><div class="mediaPath"><strong>${esc(tr('mediaDestination'))}:</strong> ${esc(data.output_dir)}</div><p>${esc(tr('mediaFiles'))}: ${files.length}</p><ul>${files.map(file=>`<li class="mediaPath">${esc(file.source)} → ${esc(file.destination)}</li>`).join('')}</ul><p>${esc(tr('mediaSkipped'))}: ${skipped.length}</p><ul>${skipped.map(file=>`<li class="mediaPath">${esc(typeof file==='string'?file:JSON.stringify(file))}</li>`).join('')}</ul>`;
}
async function previewMediaScrape(index){
 const view=mediaView;if(!view||!mediaCurrent(view)||view.busy||mediaJobs.has(view.taskId)||!view.searchToken||!Number.isInteger(index)||!view.candidates?.[index])return;
 view.busy=true;view.preview=null;mediaElement('mediaPreview').innerHTML='';mediaElement('mediaStatus').textContent=tr('mediaPreviewing');mediaBusy(view);
 try{
  const {data}=await api(`/api/tasks/${encodeURIComponent(view.taskId)}/media/preview`,{method:'POST',body:JSON.stringify({search_token:view.searchToken,index})});
  if(!mediaCurrent(view))return;
  view.preview=data;renderMediaPreview(data);mediaElement('mediaStatus').textContent=tr(data.operation==='move'&&data.source_removed_after_verification===true&&data.source_preserved===false?'mediaPreviewReady':'mediaUnsafe');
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
 const job={status:'starting',preview:view.preview};mediaJobs.set(view.taskId,job);view.busy=true;renderMediaJob(view,job);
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
function showDownloadsPage(page){selectedDownloadPage=page;document.getElementById('downloadsRunningPane').style.display=page==='running'?'block':'none';document.getElementById('downloadsDonePane').style.display=page==='done'?'block':'none';document.getElementById('scrapeAllDoneBtn').style.display=page==='done'?'inline-block':'none';document.getElementById('clearDoneBtn').style.display=page==='done'?'inline-block':'none';document.getElementById('downloadsRunningTab').classList.toggle('active',page==='running');document.getElementById('downloadsDoneTab').classList.toggle('active',page==='done');loadDownloads().catch(()=>{})}async function loadRunning(){const {data}=await api('/api/tasks/running');document.getElementById('running').innerHTML=taskTable(data,'running')}async function loadDone(){const {data}=await api('/api/tasks/done');document.getElementById('done').innerHTML=taskTable(data,'done')}async function loadDownloads(){if(selectedDownloadPage==='done')await loadDone();else await loadRunning()}async function clearDoneTasks(){if(!confirm(tr('confirmClearCompletedDownloads')))return;const btn=document.getElementById('clearDoneBtn');btn.disabled=true;btn.classList.add('busy');try{const res=await api('/api/tasks/done/clear',{method:'POST'});log(res);await loadDone();await loadHealth();alert(tr('clearDoneDone'))}catch(e){log(e.message);alert(e.message)}finally{btn.disabled=false;btn.classList.remove('busy')}}function bulkScrapeSummary(total,succeeded,failed,skipped=0){const base=lang==='zh'?`JAV 刮削结束：成功 ${succeeded}/${total}，跳过普通影视/未知 ${skipped}`:`JAV scrape finished: ${succeeded}/${total} succeeded; skipped TV/movie/unknown ${skipped}`;if(!failed.length)return base;const details=failed.map(x=>`${x.name}: ${x.error}`).join('\n');return `${base}${lang==='zh'?'，失败 '+failed.length:'; '+failed.length+' failed'}\n${details}`}async function scrapeAllDoneTasks(){const btn=document.getElementById('scrapeAllDoneBtn');const clearBtn=document.getElementById('clearDoneBtn');const status=document.getElementById('scrapeStatus');const {data}=await api('/api/tasks/done');const allTasks=data||[];const tasks=allTasks.filter(t=>t.jav_scrape_eligible===true);const skipped=allTasks.length-tasks.length;const selection=lang==='zh'?`JAV ${tasks.length} 个；跳过普通影视/未知 ${skipped} 个`:`JAV ${tasks.length}; skipped TV/movie/unknown ${skipped}`;if(!tasks.length){if(status)status.textContent=selection;alert(selection);return}if(!confirm(`${tr('confirmScrapeAll')}\n${selection}`))return;const out=document.getElementById('doneScrapeOutputPath')?.value||'/downloads/JAV_Sorted';const failed=[];let succeeded=0;btn.disabled=true;clearBtn.disabled=true;btn.classList.add('busy');try{for(const task of tasks){if(status)status.innerHTML=`<span class="spinner"></span>${lang==='zh'?'正在刮削':'Scraping'} ${succeeded+failed.length+1}/${tasks.length}：${esc(task.short_name||task.id)}`;try{await api(`/api/tasks/${encodeURIComponent(task.id)}/scrape`,{method:'POST',body:JSON.stringify({scrape_output_path:out})});succeeded++}catch(e){failed.push({name:task.short_name||task.id,error:e.message})}}const summary=bulkScrapeSummary(tasks.length,succeeded,failed,skipped);if(status)status.textContent=summary;log({bulk_scrape:{total:tasks.length,succeeded,failed,skipped}});alert(summary);await loadDone();await loadHealth()}finally{btn.disabled=false;clearBtn.disabled=false;btn.classList.remove('busy')}}async function scrapeTask(id,btn){const out=document.getElementById('doneScrapeOutputPath')?.value||'/downloads/JAV_Sorted';const status=document.getElementById('scrapeStatus');const old=btn?btn.innerHTML:'';if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML='<span class="spinner"></span>刮削中'}if(status)status.innerHTML='<span class="spinner"></span>正在刮削…';try{const res=await api(`/api/tasks/${encodeURIComponent(id)}/scrape`,{method:'POST',body:JSON.stringify({scrape_output_path:out})});log(res);if(status)status.textContent='刮削完成';alert('刮削完成：'+(res.data?.output_path||out));await loadDone()}catch(e){if(status)status.textContent=e.message;log(e.message);alert(e.message)}finally{if(btn){btn.disabled=false;btn.classList.remove('busy');btn.innerHTML=old||'刮削'}}}
async function deleteTask(id){if(!confirm('Delete?'))return;log(await api(`/api/tasks/${id}/delete`,{method:'POST'}));await refreshAll()}async function controlTask(id,action,btn){const old=btn?btn.innerHTML:'';if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${action==='pause'?'暂停中':'开始中'}`;}try{const res=await api(`/api/tasks/${encodeURIComponent(id)}/${action}`,{method:'POST'});log(res);await loadDownloads();await loadHealth()}catch(e){log(e.message);alert(e.message)}finally{if(btn){btn.disabled=false;btn.classList.remove('busy');btn.innerHTML=old}}}
function recently(ts,windowSec=900){return ts&&((Date.now()/1000)-Number(ts)<windowSec)}async function loadCodes(){const {data}=await api('/api/watchlist/codes');document.getElementById('codeList').innerHTML=data.map(c=>`<div class="codeItem ${c.has_resources?'hot':''} ${recently(c.last_checked)?'refreshed':''} ${selectedCode===c.code?'active':''}" onclick="selectCode('${c.code}')"><b>${c.code}</b> <span class="pill">${c.count||0}</span>${recently(c.last_checked)?'<span class="pill newBadge">已刷新</span>':''}<button class="danger" style="float:right" onclick="event.stopPropagation();removeCode('${c.code}')">×</button><div class="muted">${esc(c.latest_title||c.error||'')}</div></div>`).join('')||'<p class="muted">Empty</p>';if(!selectedCode&&data[0]){selectedCode=data[0].code;document.getElementById('selectedCode').textContent=selectedCode;loadResources().catch(()=>{})}}
async function selectCode(c){selectedCode=c;document.getElementById('selectedCode').textContent=c;await loadCodes();await loadResources()}async function addCodes(){const input=document.getElementById('codesInput');const btn=document.getElementById('addCodesBtn');const status=document.getElementById('codeStatus');const raw=input.value.trim();if(!raw)return;btn.disabled=true;btn.classList.add('busy');status.innerHTML=`<span class="spinner"></span>${tr('adding')}`;try{const res=await api('/api/watchlist/codes',{method:'POST',body:JSON.stringify({codes:raw})});log(res);input.value='';if(res.data?.added?.[0])selectedCode=res.data.added[0];await loadCodes();await loadHealth();status.textContent=tr('addDone');setTimeout(()=>loadCodes().catch(()=>{}),2500)}catch(e){status.textContent=e.message;log(e.message)}finally{btn.disabled=false;btn.classList.remove('busy')}}async function removeCode(c){log(await api(`/api/watchlist/codes/${encodeURIComponent(c)}`,{method:'DELETE'}));if(selectedCode===c)selectedCode=null;await loadCodes();await loadHealth()}async function refreshCodes(){const btn=document.getElementById('refreshCodesBtn');const status=document.getElementById('codeStatus');btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${tr('searching')}`;status.innerHTML=`<span class="spinner"></span>${tr('searching')}`;try{const res=await api('/api/watchlist/codes/refresh',{method:'POST'});log(res);await loadCodes();await loadHealth();status.textContent=tr('searchDone')}catch(e){status.textContent=e.message;log(e.message)}finally{btn.disabled=false;btn.classList.remove('busy');btn.textContent=tr('searchAll')}}
function setResourceSort(key){if(resourceSort.key===key){resourceSort.dir=resourceSort.dir==='desc'?'asc':'desc'}else{resourceSort={key,dir:'desc'}};loadResources()}function resourceSortLabel(key,label){const active=resourceSort.key===key;const arrow=active?(resourceSort.dir==='desc'?' ↓':' ↑'):'';return `<button class="sortBtn ${active?'active':''}" onclick="setResourceSort('${key}')">${label}${arrow}</button>`}function sortedResources(rows){const arr=[...(rows||[])];if(!resourceSort.key)return arr;const dir=resourceSort.dir==='desc'?-1:1;arr.sort((a,b)=>{let av=0,bv=0;if(resourceSort.key==='size'){av=Number(a.size_bytes||0);bv=Number(b.size_bytes||0)}else if(resourceSort.key==='sl'){av=Number(a.seeders||0);bv=Number(b.seeders||0);if(av===bv){return (Number(a.leechers||0)-Number(b.leechers||0))*(resourceSort.dir==='desc'?1:-1)}}if(av===bv)return String(a.title||'').localeCompare(String(b.title||''));return av>bv?dir:-dir});return arr}
async function loadResources(){if(!selectedCode)return;const qs=new URLSearchParams();['minGb','maxGb','kw'].forEach(id=>{const v=document.getElementById(id).value;if(v)qs.set(id==='kw'?'keyword':id.replace('Gb','_gb').toLowerCase(),v)});const {data}=await api(`/api/resources/${selectedCode}?${qs}`);const rows=sortedResources(data);document.getElementById('resources').innerHTML=`<table><thead><tr><th>Name</th><th>${resourceSortLabel('size','Size')}</th><th>${resourceSortLabel('sl','S/L')}</th><th></th></tr></thead><tbody>`+rows.map(r=>`<tr><td class="name"><a href="${esc(r.link)}" target="_blank">${esc(r.title)}</a></td><td>${r.size_text}</td><td>${r.seeders}/${r.leechers}</td><td><button onclick="pushResource(${jsArg(r.link)},${jsArg(r.code)},this,${jsArg(r.infohash||'')})">${tr('push')}</button></td></tr>`).join('')+'</tbody></table>'}function downloaderLabel(c){return {gopeed:'Gopeed',qbittorrent:'qBittorrent',aria2:'Aria2'}[c]||c||'downloader'}async function pushResource(link,code,btn,infohash){const status=document.getElementById('codeStatus');const old=btn?btn.innerHTML:'';await loadHealth().catch(()=>{});const client=currentDownloadClient||'gopeed';if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${tr('push')}`;}if(status)status.innerHTML=`<span class="spinner"></span>${tr('pushQueued')} (${downloaderLabel(client)})`;try{const res=await api('/api/resources/push',{method:'POST',body:JSON.stringify({link,code:code||selectedCode,download_client:client,infohash:infohash||null})});log(res);const used=res.data?.client||client;if(status)status.textContent=(res.data?.task_found?tr('pushDone'):tr('pushTimeout'))+` (${downloaderLabel(used)})`;await loadDownloads().catch(()=>{});await loadCodes();await loadHealth();if(selectedCode)await loadResources().catch(()=>{});}catch(e){if(status)status.textContent=e.message;log(e.message)}finally{if(btn){btn.disabled=false;btn.classList.remove('busy');btn.innerHTML=old||tr('push')}}}
async function loadActresses(){const {data}=await api('/api/watchlist/actresses');const newCount=data.filter(a=>a.has_new_work).length;document.getElementById('actressList').innerHTML=data.map(a=>`<div class="codeItem ${selectedActress===a.name?'active':''} ${recently(a.last_checked)?'refreshed':''} ${a.has_new_work?'hot newWork':''}" onclick="selectActress(${jsArg(a.name)})"><b>${esc(a.name)}</b> <span class="pill">${esc(a.latest_seen||'')}</span>${a.has_new_work?'<span class="pill newBadge">新作品</span>':''}${recently(a.last_checked)?`<span class="pill">#${esc(a.refresh_order||'')}</span>`:''}<button class="danger" style="float:right" onclick="event.stopPropagation();removeActress(${jsArg(a.name)})">×</button><div class="muted">${esc(a.has_new_work?(a.new_work_title||'刷新发现新作品'):(a.last_error||''))}</div></div>`).join('')||'<p class="muted">Empty</p>';if(!selectedActress&&data[0])selectActress(data[0].name)}async function selectActress(name){selectedActress=name;document.getElementById('selectedActress').textContent=name;document.getElementById('works').innerHTML='<p class="muted"><span class="spinner"></span>作品加载中...</p>';loadActresses().catch(()=>{});await loadWorks();markActressUpdateSeenFor(selectedActress)}async function addActress(){log('Searching...');log(await api('/api/watchlist/actresses',{method:'POST',body:JSON.stringify({name:document.getElementById('actressInput').value})}));document.getElementById('actressInput').value='';await loadActresses();await loadHealth()}async function removeActress(name){log(await api(`/api/watchlist/actresses/${encodeURIComponent(name)}`,{method:'DELETE'}));if(selectedActress===name)selectedActress=null;await loadActresses();await loadHealth()}function workCard(w){const img=w.image?`<img class="workCover" loading="lazy" src="${coverSrc(w.image)}" onerror="this.remove();this.closest('.workCard').classList.add('noCover')">`:'';const btn=w.in_watchlist?`<button class="addedBtn" disabled>${tr('added')}</button>`:(w.in_jellyfin||w.download_done)?'':`<button id="workAdd_${esc(w.code)}" onclick="addWorkCode(${jsArg(w.code)})">${tr('addToWatchlist')}</button>`;const jf=w.in_jellyfin?`<span class="pill ok">已经在Jellyfin库</span>`:'';const dl=w.downloading?`<span class="pill" style="background:#ffd166;color:#1b1020;font-weight:800">正在下载</span>`:'';const done=w.download_done?`<span class="pill" style="background:#3da5ff;color:#061426;font-weight:800">下载完成</span>`:'';return `<div class="card workCard ${w.image?'':'noCover'}">${img}<div><b>${esc(w.code)}</b> <span class="pill">${esc(w.date)}</span> ${w.is_compilation?'<span class="pill warn">合集/总集</span>':''}${jf}${dl}${done}<div>${esc(w.title)}</div><div class="row" style="margin-top:8px"><a target="_blank" href="${esc(safeUrl(w.url))}">link</a>${btn}</div></div></div>`}async function addWorkCode(code){const btn=document.getElementById(`workAdd_${code}`);if(btn){btn.disabled=true;btn.textContent=tr('addingCode')}const res=await api('/api/watchlist/codes',{method:'POST',body:JSON.stringify({codes:code})});log(res);await loadCodes();await loadHealth();await loadWorks()}let worksReq=0;async function loadWorks(){if(!selectedActress)return;const req=++worksReq;const box=document.getElementById('works');box.innerHTML='<p class="muted"><span class="spinner"></span>作品加载中...</p>';const qs=new URLSearchParams({count:document.getElementById('workCount').value||5});if(document.getElementById('since').value)qs.set('since',document.getElementById('since').value);const {data}=await api(`/api/actresses/${encodeURIComponent(selectedActress)}/works?${qs}`);if(req!==worksReq)return;box.innerHTML=data.works.map(workCard).join('')||'<p class="muted">No works</p>'}
function setScheduleGroup(prefix){const mode=document.getElementById(prefix+'SearchMode')?.value||'interval';const interval=document.getElementById(prefix+'IntervalGroup');const daily=document.getElementById(prefix+'DailyGroup');if(interval)interval.style.display=mode==='interval'?'inline-flex':'none';if(daily)daily.style.display=mode==='daily'?'inline-flex':'none'}function updateScheduleVisibility(){setScheduleGroup('code');setScheduleGroup('actress')}function updateDownloaderSettingsVisibility(){const c=document.getElementById('downloadClient')?.value||'gopeed';['gopeed','qbittorrent','aria2'].forEach(x=>{const el=document.getElementById(x+'SettingsPanel');if(el)el.style.display=x===c?'block':'none'})}async function loadSettings(){const {data}=await api('/api/settings');document.getElementById('language').value=data.language||'zh';document.getElementById('discordEnabled').checked=!!data.discord_enabled;document.getElementById('codeSearchEnabled').checked=!!data.code_search_enabled;document.getElementById('codeSearchMode').value=data.code_search_schedule_mode||'interval';document.getElementById('codeIntervalHours').value=data.code_search_interval_hours||6;document.getElementById('codeDailyTime').value=data.code_search_daily_time||'09:00';document.getElementById('actressSearchEnabled').checked=!!data.actress_search_enabled;document.getElementById('actressSearchMode').value=data.actress_search_schedule_mode||'interval';document.getElementById('actressIntervalHours').value=data.actress_search_interval_hours||12;document.getElementById('actressDailyTime').value=data.actress_search_daily_time||'09:30';updateScheduleVisibility();document.getElementById('downloadClient').value=data.download_client||'gopeed';document.getElementById('gopeedUrl').value=data.gopeed_url||'';document.getElementById('gopeedUsername').value=data.gopeed_username||'';document.getElementById('gopeedWebuiUrl').value=data.gopeed_webui_url||'';document.getElementById('gopeedDownloadPath').value=data.gopeed_download_path||'/app/Downloads/video';document.getElementById('gopeedTokenHint').textContent=data.gopeed_token_set?'当前已保存 Gopeed API Token，留空不会更改。':'当前未保存 Gopeed API Token。';document.getElementById('qbittorrentUrl').value=data.qbittorrent_url||'http://192.168.8.88:8080';document.getElementById('qbittorrentUsername').value=data.qbittorrent_username||'';document.getElementById('qbittorrentWebuiUrl').value=data.qbittorrent_webui_url||'';document.getElementById('qbittorrentDownloadPath').value=data.qbittorrent_download_path||'/downloads';document.getElementById('qbittorrentPasswordHint').textContent=data.qbittorrent_password_set?'当前已保存 qBittorrent 密码，留空不会更改。':'当前未保存 qBittorrent 密码。';document.getElementById('aria2Url').value=data.aria2_url||'http://192.168.8.88:6800/jsonrpc';document.getElementById('aria2WebuiUrl').value=data.aria2_webui_url||'';document.getElementById('aria2DownloadPath').value=data.aria2_download_path||'/downloads';document.getElementById('aria2SecretHint').textContent=data.aria2_secret_set?'当前已保存 Aria2 RPC Secret，留空不会更改。':'当前未保存 Aria2 RPC Secret。';document.getElementById('showsOutputPath').value=data.shows_output_path||'/shows';document.getElementById('moviesOutputPath').value=data.movies_output_path||'/movies';document.getElementById('scrapeOutputPath').value=data.scrape_output_path||'/downloads/JAV_Sorted';const doneOut=document.getElementById('doneScrapeOutputPath');if(doneOut)doneOut.value=data.scrape_output_path||'/downloads/JAV_Sorted';document.getElementById('scrapeRemoveTaskAfterSuccess').checked=!!data.scrape_remove_task_after_success;document.getElementById('previewImages').checked=data.preview_images!==false;document.getElementById('autoRemoveCodeAfterPush').checked=!!data.auto_remove_code_after_push;document.getElementById('downloadCompletionNotifyEnabled').checked=data.download_completion_notify_enabled!==false;document.getElementById('jellyfinEnabled').checked=!!data.jellyfin_enabled;document.getElementById('jellyfinUrl').value=data.jellyfin_url||'';document.getElementById('jellyfinApiKeyHint').textContent=data.jellyfin_api_key_set?'当前已保存 Jellyfin API Key，留空不会更改。':'当前未保存 Jellyfin API Key。';updateDownloaderSettingsVisibility()}async function saveSettings(){const body={language:document.getElementById('language').value,discord_enabled:document.getElementById('discordEnabled').checked,code_search_enabled:document.getElementById('codeSearchEnabled').checked,code_search_schedule_mode:document.getElementById('codeSearchMode').value,code_search_interval_hours:+document.getElementById('codeIntervalHours').value||6,code_search_daily_time:document.getElementById('codeDailyTime').value||'09:00',actress_search_enabled:document.getElementById('actressSearchEnabled').checked,actress_search_schedule_mode:document.getElementById('actressSearchMode').value,actress_search_interval_hours:+document.getElementById('actressIntervalHours').value||12,actress_search_daily_time:document.getElementById('actressDailyTime').value||'09:30',download_client:document.getElementById('downloadClient').value,gopeed_url:document.getElementById('gopeedUrl').value.trim(),gopeed_username:document.getElementById('gopeedUsername').value.trim(),gopeed_webui_url:document.getElementById('gopeedWebuiUrl').value.trim(),gopeed_download_path:document.getElementById('gopeedDownloadPath').value.trim(),qbittorrent_url:document.getElementById('qbittorrentUrl').value.trim(),qbittorrent_username:document.getElementById('qbittorrentUsername').value.trim(),qbittorrent_webui_url:document.getElementById('qbittorrentWebuiUrl').value.trim(),qbittorrent_download_path:document.getElementById('qbittorrentDownloadPath').value.trim(),aria2_url:document.getElementById('aria2Url').value.trim(),aria2_webui_url:document.getElementById('aria2WebuiUrl').value.trim(),aria2_download_path:document.getElementById('aria2DownloadPath').value.trim(),jellyfin_enabled:document.getElementById('jellyfinEnabled').checked,jellyfin_url:document.getElementById('jellyfinUrl').value.trim(),shows_output_path:document.getElementById('showsOutputPath').value.trim()||'/shows',movies_output_path:document.getElementById('moviesOutputPath').value.trim()||'/movies',scrape_output_path:document.getElementById('scrapeOutputPath').value.trim()||'/downloads/JAV_Sorted',scrape_remove_task_after_success:document.getElementById('scrapeRemoveTaskAfterSuccess').checked,preview_images:document.getElementById('previewImages').checked,auto_remove_code_after_push:document.getElementById('autoRemoveCodeAfterPush').checked,download_completion_notify_enabled:document.getElementById('downloadCompletionNotifyEnabled').checked};const tok=document.getElementById('botToken').value;if(tok)body.bot_token=tok;const gtok=document.getElementById('gopeedToken').value;if(gtok)body.gopeed_token=gtok;const qpass=document.getElementById('qbittorrentPassword').value;if(qpass)body.qbittorrent_password=qpass;const asec=document.getElementById('aria2Secret').value;if(asec)body.aria2_secret=asec;const jfkey=document.getElementById('jellyfinApiKey').value;if(jfkey)body.jellyfin_api_key=jfkey;log(await api('/api/settings',{method:'POST',body:JSON.stringify(body)}));document.getElementById('gopeedToken').value='';document.getElementById('qbittorrentPassword').value='';document.getElementById('aria2Secret').value='';document.getElementById('jellyfinApiKey').value='';lang=body.language;applyLang();await loadHealth();await loadSettings();if(selectedActress)await loadWorks()}document.getElementById('language')?.addEventListener('change',e=>{lang=e.target.value;applyLang()});document.getElementById('codeSearchMode')?.addEventListener('change',updateScheduleVisibility);document.getElementById('actressSearchMode')?.addEventListener('change',updateScheduleVisibility);document.getElementById('downloadClient')?.addEventListener('change',updateDownloaderSettingsVisibility);async function testGopeed(){const status=document.getElementById('gopeedTestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={gopeed_url:document.getElementById('gopeedUrl').value.trim(),gopeed_username:document.getElementById('gopeedUsername').value.trim(),gopeed_webui_url:document.getElementById('gopeedWebuiUrl').value.trim(),gopeed_download_path:document.getElementById('gopeedDownloadPath').value.trim()};const gtok=document.getElementById('gopeedToken').value;if(gtok)body.gopeed_token=gtok;try{const res=await api('/api/gopeed/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};status.textContent=d.ok?`✅ 连接成功：${d.url} | Gopeed下载目录 ${d.gopeed_download_dir||'-'} | 本应用默认路径 ${d.configured_download_path||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function testQbittorrent(){const status=document.getElementById('qbittorrentTestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={qbittorrent_url:document.getElementById('qbittorrentUrl').value.trim(),qbittorrent_username:document.getElementById('qbittorrentUsername').value.trim(),qbittorrent_webui_url:document.getElementById('qbittorrentWebuiUrl').value.trim(),qbittorrent_download_path:document.getElementById('qbittorrentDownloadPath').value.trim()};const pass=document.getElementById('qbittorrentPassword').value;if(pass)body.qbittorrent_password=pass;try{const res=await api('/api/qbittorrent/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};status.textContent=d.ok?`✅ 连接成功：${d.url} | 版本 ${d.version||'-'} | 保存路径 ${d.configured_download_path||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function testAria2(){const status=document.getElementById('aria2TestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={aria2_url:document.getElementById('aria2Url').value.trim(),aria2_webui_url:document.getElementById('aria2WebuiUrl').value.trim(),aria2_download_path:document.getElementById('aria2DownloadPath').value.trim()};const secret=document.getElementById('aria2Secret').value;if(secret)body.aria2_secret=secret;try{const res=await api('/api/aria2/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};const ver=d.version?.version||'-';status.textContent=d.ok?`✅ 连接成功：${d.url} | 版本 ${ver} | 保存路径 ${d.configured_download_path||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function testJellyfin(){const status=document.getElementById('jellyfinTestStatus');status.innerHTML='<span class="spinner"></span>测试中...';const body={jellyfin_enabled:document.getElementById('jellyfinEnabled').checked,jellyfin_url:document.getElementById('jellyfinUrl').value.trim()};const key=document.getElementById('jellyfinApiKey').value;if(key)body.jellyfin_api_key=key;try{const res=await api('/api/jellyfin/test',{method:'POST',body:JSON.stringify(body)});const d=res.data||{};status.textContent=d.ok?`✅ 连接成功：${d.server_name||d.url} | 版本 ${d.version||'-'}`:`❌ 连接失败：${d.message||d.error||'unknown'}`;log(res)}catch(e){status.textContent='❌ 连接失败：'+e.message;log(e.message)}}async function changePassword(){const current_password=document.getElementById('currentPassword').value,new_password=document.getElementById('newPassword').value;if(!current_password||!new_password)return log('Password required');log(await api('/api/auth/password',{method:'POST',body:JSON.stringify({current_password,new_password})}));alert(tr('passwordChanged'));await logout()}async function logout(){await fetch('/api/auth/logout',{method:'POST'});location.href='/'}async function manualCheck(){log(await api('/api/check',{method:'POST'}));await refreshAll()}async function refreshActresses(){const btn=document.getElementById('refreshActressesBtn');const status=document.getElementById('actressStatus');let poll=null;if(btn){btn.disabled=true;btn.classList.add('busy');btn.innerHTML=`<span class="spinner"></span>${tr('updatingWorks')}`}if(status)status.innerHTML=`<span class="spinner"></span>${tr('updatingWorks')}（逐个女优刷新，间隔约 3 秒防反扒）`;poll=setInterval(()=>loadActresses().catch(()=>{}),1800);try{const res=await api('/api/watchlist/actresses/refresh',{method:'POST'});log(res);await loadActresses();await loadHealth();if(selectedActress)await loadWorks();if(res.data?.started||res.data?.running){if(status)status.textContent=res.data?.message||'女优作品刷新已在后台开始，页面会自动更新';[5000,15000,30000,60000,120000].forEach(ms=>setTimeout(()=>{loadActresses().catch(()=>{});if(selectedActress)loadWorks().catch(()=>{})},ms));}else{const u=res.data?.updates?.length||0;if(status)status.textContent=`${tr('updateWorksDone')}：检查 ${res.data?.checked||0} 个，发现新作品 ${u} 个`}}catch(e){if(status)status.textContent=e.message;log(e.message)}finally{if(poll)clearInterval(poll);if(btn){btn.disabled=false;btn.classList.remove('busy');btn.textContent=tr('refreshWorks')}}}async function cleanJunk(){if(!confirm('Clean?'))return;log(await api('/api/clean',{method:'POST'}))}async function refreshAll(){await Promise.all([loadHealth(),loadRunning().catch(()=>{}),loadCodes().catch(()=>{}),loadActresses().catch(()=>{})])}refreshAll();setInterval(()=>{if(document.getElementById('downloads')?.classList.contains('active'))loadDownloads().catch(()=>{})},500);setInterval(loadHealth,15000);
</script></body></html>
'''

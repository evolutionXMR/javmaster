"""Ordinary media workflow: completed task -> metadata -> preview -> background import.

Search/preview never write media. Apply uses server-held selections, revalidates
completion and file identity. Confirmed apply moves sources only after verification.
"""
import asyncio
import copy
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import time
from urllib.parse import urlsplit

SOURCE_MAP = {'/downloads': '/downloads', '/video': '/downloads', '/data': '/downloads',
              '/app/Downloads/video': '/downloads', '/show': '/shows', '/shows': '/shows',
              '/film': '/movies', '/movie': '/movies', '/movies': '/movies'}
SOURCE_ROOTS = ['/downloads', '/shows', '/movies']
BLOCKED = {'jav_sorted', 'mdc_failed', 'tobesorted', 'chinese_sorted'}
# Real downloader temp suffixes only; "Dune.Part.Two.2024.mkv" is complete.
INCOMPLETE = ('.part', '.!qb', '.aria2', '.crdownload', '.tmp', '.gopeed')
VIDEO = {'.mkv', '.mp4', '.avi', '.mov', '.m4v', '.ts', '.m2ts', '.wmv', '.webm', '.mpg', '.mpeg'}
SIDECARS = {'.srt', '.ass', '.ssa', '.sub', '.idx', '.vtt', '.sup'}
SEARCHES, PREVIEWS, JOBS, ACTIVE = {}, {}, {}, {}
TTL = 1800


def map_source(value):
    raw = str(value or '').replace('\\', '/')
    parts = PurePosixPath(raw)
    if not raw.startswith('/') or '..' in parts.parts or any(ord(c) < 32 for c in raw):
        raise ValueError('任务文件路径无效或越界')
    for prefix in sorted(SOURCE_MAP, key=len, reverse=True):
        if raw == prefix or raw.startswith(prefix + '/'):
            relative = parts.relative_to(prefix)
            if not relative.parts:
                raise ValueError('不能将整个下载或媒体库根目录作为刮削源')
            if any(p.lower() in BLOCKED or p.lower().endswith(INCOMPLETE) for p in relative.parts):
                raise ValueError('已整理/未完成目录不能作为刮削源')
            root = Path(SOURCE_MAP[prefix])
            candidate = root / relative
            for path in (candidate, *candidate.parents):
                if path.is_symlink():
                    raise ValueError('拒绝使用符号链接作为源路径')
            if not candidate.resolve().is_relative_to(root.resolve()):
                raise ValueError('源路径越界')
            return candidate
    raise ValueError('下载路径没有对应挂载，仅支持下载目录、shows 和 movies')


def _identity(task):
    return str(task.get('hash') or task.get('id') or task.get('gid') or '')


def _same_task_id(client, left, right):
    return str(left).lower() == str(right).lower() if client in ('qbittorrent', 'aria2') else str(left) == str(right)


def _filename(value):
    text = str(value or '').replace('\\', '/')
    p = PurePosixPath(text)
    if not text or p.is_absolute() or '..' in p.parts:
        raise ValueError('下载器返回了无效相对文件路径')
    return text


def _error_text(response):
    if isinstance(response, dict):
        return str(response.get('error') or response.get('message') or response.get('msg') or response)[:200]
    return type(response).__name__ + ': ' + str(response)[:200]


def _clean_os_errors(func):
    """Public entry points: filesystem errors become ValueError (clean HTTP 400)."""
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except OSError as exc:
            raise ValueError('读取任务文件失败: ' + (f'{exc.strerror}: {exc.filename}' if exc.strerror and exc.filename else str(exc) or type(exc).__name__)) from exc
    return wrapper


@_clean_os_errors
async def load_task(core, task_id):
    client = await core.selected_download_client()
    tasks = await core.list_tasks('done', client)
    detail = next((t for t in tasks if _same_task_id(client, _identity(t), str(task_id))), None)
    if not detail:
        raise ValueError('该任务未下载完成或已不在当前下载器中')
    if core.classify_task_media(detail, client).get('media_type') != 'tv_movie':
        raise ValueError('影视刮削仅支持已识别的普通影视任务')
    name = str(detail.get('name') or '')
    entries = []
    # task_root: the task's own top-level folder (never a shared save/category
    # directory). It bounds source-directory pruning only, not authorization.
    task_root = None
    if client == 'qbittorrent':
        if float(detail.get('progress', 0)) < 1:
            raise ValueError('任务尚未下载完成')
        base = str(detail.get('save_path') or '').rstrip('/')
        content = str(detail.get('content_path') or '').rstrip('/')
        if not base:
            raise ValueError('qBittorrent 没有返回保存路径，拒绝猜测源路径')
        if not content or content == base:
            # Multi-file torrent saved without a subfolder: it owns no folder,
            # so every member is authorised as an exact file below.
            boundary = None
        else:
            boundary = map_source(content)
        # Multi-file torrents report their root folder; single-file torrents
        # (or a no-subfolder layout, where content_path == save_path) own none.
        if boundary is not None and content.startswith(base + '/') and boundary.is_dir() and not boundary.is_symlink():
            task_root = boundary
        records = await core.qbittorrent_api('torrents/files', data={'hash': _identity(detail)})
        if not isinstance(records, list):
            raise ValueError('qBittorrent 文件列表查询失败: ' + _error_text(records))
        if any(not isinstance(f, dict) for f in records):
            raise ValueError('qBittorrent 返回了无效的文件列表')
        for f in records:
            if f.get('priority', 1) == 0:
                continue
            raw = base + '/' + _filename(f.get('name'))
            entries.append((raw, int(f.get('size', 0)), float(f.get('progress', 0)) >= 1))
    elif client == 'aria2':
        if detail.get('status') != 'complete':
            raise ValueError('Aria2 任务尚未完成')
        name = ((detail.get('bittorrent') or {}).get('info') or {}).get('name') or name
        boundary = None
        files = detail.get('files') or []
        if not isinstance(files, list) or any(not isinstance(f, dict) for f in files):
            raise ValueError('Aria2 返回了无效的文件列表')
        for f in files:
            if str(f.get('selected', 'true')).lower() == 'false':
                continue
            entries.append((f.get('path'), int(f.get('length', 0)), int(f.get('completedLength', 0)) >= int(f.get('length', 0))))
    elif client == 'gopeed':
        from urllib.parse import quote
        response = await core.gopeed_api('tasks/' + quote(_identity(detail), safe=''))
        if not isinstance(response, dict) or not isinstance(response.get('data') or {}, dict):
            raise ValueError('Gopeed 任务详情查询失败: ' + _error_text(response))
        full = response.get('data') or {}
        if full.get('status') != 'done':
            raise ValueError('Gopeed 任务当前未完成，请刷新后重试')
        meta = full.get('meta') or {}
        opts, res = meta.get('opts') or {}, meta.get('res') or {}
        name = str(full.get('name') or res.get('name') or name)
        base = str(opts.get('path') or '').rstrip('/')
        if not base:
            raise ValueError('Gopeed 没有返回任务保存路径 (opts.path)，拒绝猜测源路径')
        records = res.get('files') or []
        if not isinstance(records, list) or any(not isinstance(f, dict) for f in records):
            raise ValueError('Gopeed 返回了无效的文件清单')
        if not records:
            raise ValueError('Gopeed 没有返回可信文件清单，拒绝猜测源路径')
        # Gopeed resource name is the torrent folder; File.path is a directory,
        # File.name is the basename. opts.name replaces the resource name for a
        # multifile task, or replaces the filename for a single-file resource.
        resource_folder = str(res.get('name') or '')
        folder = str(opts.get('name') or resource_folder) if resource_folder else ''
        boundary = map_source(base + '/' + _filename(folder)) if folder else None
        if resource_folder and boundary is not None and boundary.is_dir() and not boundary.is_symlink():
            task_root = boundary
        selected = opts.get('selectFiles')
        for index, f in enumerate(records):
            if isinstance(selected, list) and str(index) not in {str(x) for x in selected}:
                continue
            directory = _filename(f['path']) if f.get('path') else ''
            filename = _filename(opts.get('name') if not resource_folder and len(records) == 1 and opts.get('name') else f.get('name'))
            relative = '/'.join(p for p in (folder, directory, filename) if p)
            entries.append((base + '/' + relative, int(f.get('size', 0)), True))
        if not entries:
            raise ValueError('Gopeed 任务没有选中的文件')
    else:
        raise ValueError('当前下载器不支持普通影视刮削')
    paths, signatures = [], []
    for raw, expected, completed in entries:
        if Path(str(raw)).suffix.lower() not in VIDEO | SIDECARS:
            if str(raw).lower().endswith(INCOMPLETE):
                raise ValueError('任务包含未完成文件，已拒绝刮削')
            continue
        if not completed:
            raise ValueError('任务包含未下载完成的视频或字幕')
        path = map_source(raw)
        if boundary and path != boundary and not path.is_relative_to(boundary):
            raise ValueError('文件不属于该下载任务目录')
        if not path.is_file():
            raise ValueError('任务源文件不存在，请检查下载器路径挂载: ' + str(path))
        stat = path.stat()
        if stat.st_size <= 0 or (expected > 0 and stat.st_size != expected):
            raise ValueError('源文件大小与已完成任务不一致: ' + path.name)
        if str(path) in paths:
            continue
        paths.append(str(path))
        signatures.append((str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))
    if not any(Path(p).suffix.lower() in VIDEO for p in paths):
        raise ValueError('任务中没有可刮削的已完成视频')
    if client == 'aria2':
        task_root = _aria2_task_root(detail, paths)
    if task_root is not None and (str(task_root) in SOURCE_ROOTS or str(task_root) in SOURCE_MAP.values()):
        task_root = None

    def owned(p):
        return task_root is not None and Path(p) != task_root and Path(p).is_relative_to(task_root)
    # Authorize exact task directories, not whole library roots. Files outside
    # the task's own folder (loose in a shared save/category directory or a
    # library root) authorize only that one regular file.
    roots = sorted({str(Path(p).parent) if owned(p) else p for p in paths})
    return {'client': client, 'task_id': _identity(detail), 'name': name or Path(paths[0]).stem,
            'files': paths, 'signature': signatures, 'source_roots': roots,
            'task_root': str(task_root) if task_root is not None else None}


def _aria2_task_root(detail, paths):
    """Multi-file BitTorrent root folder named info.name, else no owned folder."""
    bt = detail.get('bittorrent') or {}
    name = str((bt.get('info') or {}).get('name') or '')
    if bt.get('mode') != 'multi' or not name or PurePosixPath(name).name != name or name in ('.', '..'):
        return None
    common = Path(os.path.commonpath([str(Path(p).parent) for p in paths]))
    for candidate in (common, *common.parents):
        if candidate.name == name:
            return candidate if candidate.is_dir() and not candidate.is_symlink() else None
    return None


def _prune():
    now = time.monotonic()
    # A preview linked to an accepted job is its recovery/idempotency key.
    # Never capacity-prune it while running or during the result recovery TTL.
    def protected(value):
        job = JOBS.get(value.get('job_id'))
        return bool(job and (job.get('status') == 'running' or now - job.get('completed', job.get('created', now)) <= TTL))
    for store in (SEARCHES, PREVIEWS, JOBS):
        for key, value in list(store.items()):
            if value.get('status') != 'running' and not protected(value) and now - value.get('completed', value.get('created', now)) > TTL:
                store.pop(key, None)
        if len(store) > 200:
            retained_jobs = {v.get('job_id') for v in PREVIEWS.values() if protected(v)}
            for key, value in list(store.items()):
                if value.get('status') != 'running' and not protected(value) and not (store is JOBS and key in retained_jobs):
                    store.pop(key, None)
                    if len(store) <= 200:
                        break


def _token(store, token, task_id):
    _prune()
    value = store.get(token)
    if not value or not _same_task_id(value['context']['client'], value['context']['task_id'], task_id):
        raise ValueError('预览已过期或不属于此任务，请重新搜索')
    return value


async def _unchanged(core, saved):
    current = await load_task(core, saved['task_id'])
    if current['client'] != saved['client'] or current['signature'] != saved['signature']:
        raise ValueError('下载器或源文件已变化，请重新预览')
    return current


async def _jellyfin_request(core, method, endpoint, **kwargs):
    import aiohttp
    conn = await core.jellyfin_connection_settings(include_secret=True)
    if not conn.get('enabled') or not conn.get('url') or not conn.get('api_key'):
        raise ValueError('请先在设置中启用并连接 Jellyfin，以获取电影/剧集元数据')
    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(method, conn['url'] + endpoint,
                                       headers=core.jellyfin_headers(conn),
                                       timeout=aiohttp.ClientTimeout(total=40),
                                       allow_redirects=False, **kwargs) as response:
                if response.status != 200:
                    raise ValueError('Jellyfin 元数据查询失败 HTTP ' + str(response.status))
                return await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise ValueError('Jellyfin 元数据查询超时或连接失败') from None


async def _remote_metadata(core, info, kind):
    info = {**info, 'MetadataLanguage': 'zh-CN', 'MetadataCountryCode': 'CN'}
    raw = await _jellyfin_request(core, 'POST', '/Items/RemoteSearch/' + ('Series' if kind == 'tv' else 'Movie'),
        json={'SearchInfo': info, 'SearchProviderName': 'TheMovieDb', 'IncludeDisabledProviders': False})
    if not isinstance(raw, list):
        raise ValueError('Jellyfin 返回了无效元数据')
    results, seen = [], set()
    for item in raw:
        if not isinstance(item, dict) or not item.get('Name') or not isinstance(item.get('ProviderIds'), dict):
            continue
        ids = {str(k): str(v) for k, v in item['ProviderIds'].items() if k.lower() in {'tmdb', 'imdb', 'tvdb'} and v}
        identity = tuple(sorted(ids.items()))
        if not ids or identity in seen:
            continue
        seen.add(identity)
        results.append({**{k: item.get(k) for k in ('Name', 'ProductionYear', 'Overview', 'ImageUrl', 'SearchProviderName', 'PremiereDate')}, 'ProviderIds': ids})
    return results[:20]


async def metadata_search(core, title, kind, year):
    info = {'Name': title}
    if year:
        info['Year'] = year
    return await _remote_metadata(core, info, kind)


def _same_provider(a, b):
    # One identity rule for planner and service: TMDB alone decides when both
    # sides have it (other differing IDs only warn); otherwise all common IDs.
    import normal_media
    return normal_media.provider_match(a, b)[0]


# Jellyfin's container path of a Shows library -> this container's path. Same
# host directory, different mount names (Jellyfin /shows, qBittorrent /show).
LIBRARY_SHOWS_MAP = {prefix: root for prefix, root in SOURCE_MAP.items() if root == '/shows'}


def map_library_path(value, output_root):
    """Map a Jellyfin Series folder to a container path strictly inside the
    configured shows output root; None (refused) for anything else."""
    raw = str(value or '').replace('\\', '/').rstrip('/')
    parts = PurePosixPath(raw)
    if not raw.startswith('/') or '..' in parts.parts or '.' in parts.parts or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return None
    for prefix in sorted(LIBRARY_SHOWS_MAP, key=len, reverse=True):
        if raw == prefix or raw.startswith(prefix + '/'):
            mapped = PurePosixPath(LIBRARY_SHOWS_MAP[prefix]) / parts.relative_to(prefix)
            break
    else:
        return None
    root = PurePosixPath(str(output_root))
    if mapped == root or not mapped.is_relative_to(root):
        return None
    return str(mapped)


async def _paged_items(core, endpoint, params):
    rows = []
    for offset in range(0, 5000, 200):
        data = await _jellyfin_request(core, 'GET', endpoint, params={**params, 'StartIndex': offset, 'Limit': 200})
        page = data.get('Items') or []
        rows.extend(page)
        if not page or len(page) < 200 or len(rows) >= data.get('TotalRecordCount', 5000):
            break
    return rows


async def metadata_details(core, selected, kind, output_root=None):
    # Refresh by provider ID after a user selection, never take a text search's
    # first result as an implicit match.
    import normal_media
    results = await _remote_metadata(core, {'ProviderIds': selected['ProviderIds']}, kind)
    matched = next((r for r in results if _same_provider(r['ProviderIds'], selected['ProviderIds'])), None)
    if not matched:
        raise ValueError('选定的元数据身份无法确认，请重新搜索')
    if kind == 'tv':
        warnings, paths, skipped = [], set(), 0
        try:
            series = await _paged_items(core, '/Items', {'Recursive': 'true', 'IncludeItemTypes': 'Series', 'Fields': 'ProviderIds,Path', 'EnableUserData': 'false', 'EnableImages': 'false'})
            rows = [row for row in series if isinstance(row, dict) and _same_provider(row.get('ProviderIds'), matched['ProviderIds'])]
            for row in rows:
                ok, conflicts = normal_media.provider_match(row.get('ProviderIds'), matched['ProviderIds'])
                if ok and conflicts:
                    warnings.append('Jellyfin 剧集 TMDB ID 一致但 ' + '/'.join(conflicts) + ' ID 不同，按 TMDB 匹配')
                if output_root is not None and row.get('Path'):
                    mapped = map_library_path(row['Path'], output_root)
                    if mapped is None:
                        warnings.append('Jellyfin 剧集目录不在剧集输出目录内，未复用: ' + str(row['Path'])[:300])
                    else:
                        paths.add(mapped)
            episodes = {}
            for row in rows:
                from urllib.parse import quote
                endpoint = '/Shows/' + quote(str(row['Id']), safe='') + '/Episodes'
                for ep in await _paged_items(core, endpoint, {'Fields': 'ProviderIds,Overview', 'EnableUserData': 'false', 'EnableImages': 'false'}):
                    if not isinstance(ep, dict) or not isinstance(ep.get('ParentIndexNumber'), int) or not isinstance(ep.get('IndexNumber'), int):
                        continue
                    # Per-episode sanitising: one long CJK title or odd
                    # provider ID in any library episode never fails preview.
                    clean = normal_media.sanitize_episode_metadata(ep)
                    if clean is None:
                        skipped += 1
                        continue
                    episodes.setdefault((clean['ParentIndexNumber'], clean['IndexNumber']), clean)
            matched['Episodes'] = [episodes[k] for k in sorted(episodes)]
        except (ValueError, KeyError, TypeError):
            matched['Episodes'] = []
        if skipped:
            warnings.append(f'已跳过 {skipped} 条季/集号超出范围的库分集元数据')
        if paths:
            matched['SeriesPaths'] = sorted(paths)
        if not matched.get('Episodes'):
            warnings.append('当前库没有匹配分集元数据；本次生成剧集资料及季集号，分集标题/简介交由 Jellyfin 后续补全。')
        if warnings:
            matched['Warnings'] = warnings
    return matched


@_clean_os_errors
async def search(core, task_id, query=None, kind='auto', year=None):
    import normal_media
    _prune()
    context = await load_task(core, task_id)
    automatic = query is None and kind == 'auto'
    inferred = normal_media.infer_media_query(str(query or context['name']), context['files']) if not query or kind == 'auto' else {'title': query, 'kind': kind}
    kind = inferred['kind'] if kind == 'auto' else kind
    if kind not in ('tv', 'movie'):
        raise ValueError('影视类型无效')
    title = str(query or inferred['title']).strip()
    year = inferred.get('year') if automatic and year is None else year
    if not title or len(title) > 200 or (year is not None and not 1870 <= year <= 2100):
        raise ValueError('请填写有效片名和年份')
    candidates = await metadata_search(core, title, kind, year)
    token = secrets.token_urlsafe(24)
    SEARCHES[token] = {'context': context, 'candidates': candidates, 'kind': kind, 'created': time.monotonic()}
    return {'search_token': token, 'query': {'title': title, 'kind': kind, 'year': year},
            'candidates': candidates, 'file_count': sum(Path(p).suffix.lower() in VIDEO for p in context['files'])}


def _output_root(settings, kind):
    base = Path('/shows' if kind == 'tv' else '/movies')
    path = Path(settings.get('shows_output_path' if kind == 'tv' else 'movies_output_path') or str(base))
    if not path.is_absolute() or '..' in path.parts or not path.is_relative_to(base):
        raise ValueError('影视输出路径必须在 ' + str(base) + ' 挂载内')
    if not base.is_dir() or not path.is_dir():
        raise ValueError('影视输出目录未挂载或不存在: ' + str(path))
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('影视输出路径不能是符号链接')
    return str(path)


@_clean_os_errors
async def preview(core, task_id, search_token, index):
    item = _token(SEARCHES, search_token, task_id)
    if not isinstance(index, int) or index < 0 or index >= len(item['candidates']):
        raise ValueError('请选择有效的元数据条目')
    context = await _unchanged(core, item['context'])
    settings = await core.get_settings()
    output = _output_root(settings, item['kind'])
    import normal_media
    metadata = await metadata_details(core, copy.deepcopy(item['candidates'][index]), item['kind'], output_root=output)
    plan = await asyncio.to_thread(normal_media.build_plan, context['files'], metadata, item['kind'], output, context['source_roots'],
                                   task_root=context.get('task_root'))
    token = secrets.token_urlsafe(24)
    PREVIEWS[token] = {'context': context, 'plan': plan, 'metadata': metadata, 'output': output,
                       'kind': item['kind'], 'created': time.monotonic()}
    # Service-side metadata warnings are shown, never stored in the plan
    # (move_plan compares a freshly rebuilt plan with the stored one).
    extra = [str(w) for w in (metadata.get('Warnings') or [])] if isinstance(metadata, dict) else []
    shown = {**plan, 'warnings': list(plan.get('warnings') or []) + extra} if extra else dict(plan)
    return {**shown, 'preview_token': token, 'operation': 'move', 'source_preserved': False, 'source_removed_after_verification': True}


async def _poster(url):
    # Metadata-provider image only: never forward the Jellyfin key or fetch user URLs.
    import aiohttp
    parts = urlsplit(str(url or ''))
    if parts.scheme != 'https' or parts.hostname != 'image.tmdb.org' or parts.username or parts.password:
        return None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False) as response:
                if response.status != 200:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > 10 * 1024 * 1024:
                        return None
                return bytes(data) if data.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9') else None
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None


def _check_downloader_result(response):
    if isinstance(response, dict) and (response.get('error') or response.get('ok') is False or response.get('code') not in (None, 0)):
        raise ValueError('下载器操作失败，已停止文件处理: ' + str(response.get('error') or response.get('message') or response.get('code')))


async def _stop_for_move(core, context):
    """Stop/verify the captured task only; never resume it after moving sources.

    Returns True only when this call issued the pause/stop request, so a
    failure before any source was moved can resume seeding. A failure after
    issuing the request carries ``paused_for_move=True`` on the exception.
    """
    client, task_id = context['client'], context['task_id']
    if client == 'qbittorrent':
        stopped = {'stoppedUP', 'pausedUP'}
        paused = False
        try:
            for attempt in range(10):
                rows = await core.qbittorrent_api('torrents/info', data={'hashes': task_id})
                _check_downloader_result(rows)
                row = next((r for r in rows if _same_task_id(client, _identity(r), task_id)), None) if isinstance(rows, list) else None
                if not row or float(row.get('progress') or 0) < 1:
                    raise ValueError('下载任务已变化或未完成，拒绝移动')
                if row.get('state') in stopped:
                    return paused
                if attempt == 0:
                    paused = True  # resuming an already-running task is harmless
                    response = await core.qbittorrent_api('torrents/pause', method='POST', data={'hashes': task_id})
                    if isinstance(response, dict) and '404' in str(response.get('error') or ''):
                        response = await core.qbittorrent_api('torrents/stop', method='POST', data={'hashes': task_id})
                    _check_downloader_result(response)
                else:
                    await asyncio.sleep(0.3)
            raise ValueError('无法确认下载任务已停止；未移动任何源文件')
        except Exception as exc:
            if paused:
                exc.paused_for_move = True
            raise
    elif client == 'aria2':
        detail = await core.aria2_rpc('aria2.tellStatus', [task_id, ['status','uploadSpeed']])
        _check_downloader_result(detail)
        if not isinstance(detail, dict) or detail.get('status') != 'complete' or int(detail.get('uploadSpeed') or 0) > 0:
            raise ValueError('Aria2 任务尚未完全停止，请停止做种后重试')
    elif client == 'gopeed':
        from urllib.parse import quote
        response = await core.gopeed_api('tasks/' + quote(task_id, safe=''))
        _check_downloader_result(response)
        detail = response.get('data') or {}
        progress = detail.get('progress') or {}
        if detail.get('status') != 'done' or float(progress.get('uploadSpeed') or 0) > 0:
            raise ValueError('Gopeed 任务尚未完全停止，请停止做种后重试')
    else:
        raise ValueError('当前下载器无法确认停止状态')


async def _remove_record_after_move(core, context):
    """Optional record-only deletion, always tied to the original client."""
    client, task_id = context['client'], context['task_id']
    if client == 'qbittorrent':
        response = await core.qbittorrent_api('torrents/delete', method='POST', data={'hashes': task_id, 'deleteFiles': 'false'})
    elif client == 'aria2':
        response = await core.aria2_rpc('aria2.removeDownloadResult', [task_id])
    else:
        from urllib.parse import quote
        response = await core.gopeed_api('tasks/' + quote(task_id, safe='') + '?force=false', method='DELETE')
    _check_downloader_result(response)
    if any(_same_task_id(client, _identity(t), task_id) for t in await core.list_tasks('done', client)):
        raise ValueError('下载器仍显示该任务，请手动清除任务记录（不要删除文件）')


async def _resume_after_failed_move(core, context):
    """Resume only the task we paused; qBittorrent 5 renamed resume to start."""
    client, task_id = context['client'], context['task_id']
    if client != 'qbittorrent':
        raise ValueError('当前下载器不支持自动恢复任务')
    response = await core.qbittorrent_api('torrents/resume', method='POST', data={'hashes': task_id})
    if isinstance(response, dict) and '404' in str(response.get('error') or ''):
        response = await core.qbittorrent_api('torrents/start', method='POST', data={'hashes': task_id})
    _check_downloader_result(response)


def _sources_touched(result):
    return isinstance(result, dict) and bool(result.get('source_removed') or result.get('moved') or result.get('recovery_sources'))


async def _downloader_after_failure(core, context, result):
    """Resume seeding when no source was moved; otherwise keep the task paused."""
    state: dict = {'paused_for_move': True, 'resumed': False, 'kept_paused': True}
    if _sources_touched(result):
        state['reason'] = '已有源文件被移动或待恢复，下载任务保持暂停以免重新下载/校验；请先处理 remaining_sources / recovery_sources'
    else:
        try:
            await _resume_after_failed_move(core, context)
            state.update(resumed=True, kept_paused=False, reason='未移动任何源文件，已恢复下载任务继续做种')
        except Exception as exc:
            state.update(resume_error=str(exc), reason='未移动任何源文件，但自动恢复下载任务失败，请手动继续')
    result: dict = dict(result) if isinstance(result, dict) else {'moved': 0, 'source_removed': 0}
    result['downloader_task'] = state
    return result


def _downloader_after_success(context, paused, record_removed):
    """Success: sources are gone, so the task is never resumed. Tell the UI
    whether it is still paused and that resuming would re-download."""
    if record_removed:
        return {'paused_for_move': bool(paused), 'kept_paused': False,
                'reason': '影片已移动，下载任务记录已清除（未删除文件）'}
    if context.get('client') == 'qbittorrent':
        return {'paused_for_move': bool(paused), 'kept_paused': True,
                'reason': '源文件已移入媒体库，下载任务保持暂停；不要继续/恢复该任务，否则 qBittorrent 会重新下载缺失文件。可在下载器中仅删除任务记录（不删除文件）。'}
    return {'paused_for_move': False, 'kept_paused': False,
            'reason': '源文件已移入媒体库；不要重新开始该下载任务，否则下载器会重新下载缺失文件。可仅删除任务记录（不删除文件）。'}


async def _run(core, item, job_id, key):
    result = None
    paused = False
    try:
        await _unchanged(core, item['context'])
        settings = await core.get_settings()
        if _output_root(settings, item['kind']) != item['output']:
            raise ValueError('输出设置已变化，请重新预览')
        import normal_media
        poster = await _poster(item['metadata'].get('ImageUrl'))
        paused = await _stop_for_move(core, item['context']) is True
        await _unchanged(core, item['context'])  # Revalidate after stopping and metadata retrieval.
        result = await asyncio.to_thread(normal_media.move_plan, item['plan'], poster)
        JOBS[job_id]['result'] = result
        result['task_record_removed'] = False
        if settings.get('scrape_remove_task_after_success'):
            try:
                await _remove_record_after_move(core, item['context'])
                result['task_record_removed'] = True
            except Exception as exc:
                result.setdefault('warnings', []).append('影片已移动，但下载任务记录未清除: ' + str(exc))
        if not poster:
            result.setdefault('warnings', []).append('封面未下载；已保留元数据，Jellyfin 可按 Provider ID 后续补全。')
        result['downloader_task'] = _downloader_after_success(item['context'], paused, result['task_record_removed'])
        JOBS[job_id].update(status='done', result=result)
    except Exception as exc:
        partial = getattr(exc, 'result', None) or result
        if paused or getattr(exc, 'paused_for_move', False) is True:
            try:
                partial = await _downloader_after_failure(core, item['context'], partial)
            except Exception:
                pass  # never lose the structured move result
        JOBS[job_id].update(status='error', error=str(exc), result=partial)
    finally:
        JOBS[job_id]['completed'] = time.monotonic()
        ACTIVE.pop(key, None)
        JOBS[job_id].pop('worker', None)


async def apply(core, task_id, preview_token):
    item = _token(PREVIEWS, preview_token, task_id)
    # Retry after a successful move cannot reload sources that no longer exist.
    if item.get('job_id'):
        job = JOBS.get(item['job_id'])
        if not job:
            raise ValueError('移动结果已过期，请刷新下载列表，不要重复移动')
        return {'job_id': item['job_id'], 'status': job['status']}
    context = await _unchanged(core, item['context'])
    key = (context['client'], context['task_id'])
    if key in ACTIVE:
        if item.get('job_id') != ACTIVE[key]:
            raise ValueError('该任务正在使用另一份预览刮削，请等待完成；未采用新的匹配结果')
        return {'job_id': ACTIVE[key], 'status': JOBS[ACTIVE[key]]['status']}
    if item.get('job_id'):
        return {'job_id': item['job_id'], 'status': JOBS[item['job_id']]['status']}
    job_id = secrets.token_urlsafe(24)
    JOBS[job_id] = {'status': 'running', 'result': None, 'error': None, 'created': time.monotonic()}
    ACTIVE[key] = job_id
    item['job_id'] = job_id
    JOBS[job_id]['worker'] = asyncio.create_task(_run(core, item, job_id, key))
    return {'job_id': job_id, 'status': 'running'}


def job_status(job_id):
    _prune()
    job = JOBS.get(job_id)
    if not job:
        raise ValueError('刮削任务不存在或服务已重启，请重新预览')
    return {k: job[k] for k in ('status', 'result', 'error')}

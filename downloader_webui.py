"""Resolve the selected downloader's browser URL without exposing API secrets."""
from urllib.parse import urlsplit, urlunsplit


def downloader_webui_url(settings):
    client = str(settings.get("download_client") or "gopeed").lower()
    if client not in {"gopeed", "qbittorrent", "aria2"}:
        raise ValueError("不支持的下载器 / Unsupported downloader")
    override = str(settings.get(f"{client}_webui_url") or "").strip()
    if client == "aria2" and not override:
        raise ValueError("请先在设置中填写 Aria2 网页端地址（AriaNg 等），不能使用 JSON-RPC 地址。 / Configure the Aria2 Web UI URL in Settings first.")
    raw = override or str(settings.get(f"{client}_url") or "").strip()
    invalid = "下载器网页地址无效：请在设置中填写不含账号密码的 HTTP(S) 地址。 / Configure a valid HTTP(S) Web UI URL without credentials."
    if not raw or any(ord(c) <= 32 or ord(c) == 127 for c in raw) or "\\" in raw:
        raise ValueError(invalid)
    try:
        parts = urlsplit(raw)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None or parts.password is not None:
            raise ValueError(invalid)
        _ = parts.port  # Validate malformed/out-of-range ports too.
    except ValueError:
        raise ValueError(invalid) from None
    path = parts.path.rstrip("/")
    if client == "aria2" and path.lower().endswith("/jsonrpc"):
        raise ValueError("Aria2 JSON-RPC 不是网页端地址。 / Aria2 JSON-RPC is not a Web UI.")
    if override:
        return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, parts.fragment))
    suffix = {"gopeed": "/api/v1", "qbittorrent": "/api/v2"}.get(client)
    if suffix and path.endswith(suffix):
        path = path[:-len(suffix)]
    # Never forward an API query token or fragment to the browser.
    return urlunsplit((parts.scheme, parts.netloc, path + "/", "", ""))

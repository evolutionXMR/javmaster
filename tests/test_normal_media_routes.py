"""Real ASGI routing/auth/validation; metadata service calls are mocked.

NORMAL_MEDIA_ROUTE_STUBS=1 explicitly enables isolated imports for a source-only
checkout without app_core dependencies. Full integration runs must omit it.
"""
import json
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

if os.environ.get("NORMAL_MEDIA_ROUTE_STUBS") == "1":
    # Test-only isolation, never an application fallback or fabricated service.
    for name in ("app_core", "normal_media_service", "aiohttp", "downloader_webui"):
        sys.modules[name] = types.ModuleType(name)
    sys.modules["downloader_webui"].downloader_webui_url = Mock()

import web


class NormalMediaRouteTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, path, body=None, method="POST", authenticated=True):
        messages = []
        session = "normal-media-routes-test-only"
        if authenticated:
            web.SESSIONS.add(session)
        raw = json.dumps(body if body is not None else {}).encode() if method == "POST" else b""
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": [(b"content-type", b"application/json"), (b"cookie", f"{web.SESSION_COOKIE}={session if authenticated else 'invalid'}".encode())],
                 "server": ("test", 80), "client": ("test", 123)}
        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}
        async def send(message):
            messages.append(message)
        try:
            await web.app(scope, receive, send)
        finally:
            web.SESSIONS.discard(session)
        start = next(m for m in messages if m["type"] == "http.response.start")
        return start["status"], json.loads(b"".join(m.get("body", b"") for m in messages))

    async def test_apply_requires_explicit_move_confirmation(self):
        for payload, expected in [({'preview_token':'p'},422), ({'preview_token':'p','confirm_move':False},400), ({'preview_token':'p','confirm_move':1},422)]:
            with self.subTest(payload=payload), patch.object(web.normal_media_service, 'apply', AsyncMock(return_value={})) as call:
                status, _ = await self.request('/api/tasks/task/media/apply', payload)
                self.assertEqual(status, expected)
                call.assert_not_awaited()

    async def test_search_route_exists_and_requires_auth(self):
        code, data = await self.request("/api/tasks/task-42/media/search", authenticated=False)
        self.assertEqual(code, 401)
        self.assertEqual(data["detail"], "Login required")

    async def test_search_passes_defaults_and_edited_query(self):
        result = {"search_token": "search-token", "query": {"title": "Show", "kind": "tv", "year": 2020},
                  "candidates": [{"Name": "Show", "ProductionYear": 2020, "ProviderIds": {"Tmdb": "12"}, "Overview": "Overview"}], "file_count": 2}
        for payload, expected in [({}, (None, "auto", None)), ({"query": "Edited", "kind": "movie", "year": 2022}, ("Edited", "movie", 2022))]:
            with self.subTest(payload=payload), patch.object(web.normal_media_service, "search", AsyncMock(return_value=result), create=True) as service:
                code, data = await self.request("/api/tasks/task-42/media/search", payload)
                self.assertEqual(code, 200)
                self.assertEqual(data, {"ok": True, "data": result})
                service.assert_awaited_once_with(web.app_core, "task-42", *expected)

    async def test_search_input_validation(self):
        for payload in [{"kind": "episode"}, {"kind": None}, {"query": []}, {"query": 22}, {"year": "bad"}, {"year": 2020.5}, {"year": True}, {"source": "/etc"}]:
            with self.subTest(payload=payload), patch.object(web.normal_media_service, "search", AsyncMock(), create=True) as service:
                code, _ = await self.request("/api/tasks/task-42/media/search", payload)
                self.assertEqual(code, 422)
                service.assert_not_called()

    async def test_search_value_error_is_400(self):
        with patch.object(web.normal_media_service, "search", AsyncMock(side_effect=ValueError("not completed")), create=True):
            code, data = await self.request("/api/tasks/task-42/media/search")
        self.assertEqual(code, 400)
        self.assertEqual(data["detail"], "not completed")


    async def test_preview_apply_job_authentication(self):
        cases = [("/api/tasks/task/media/preview", {"search_token": "s", "index": 0}, "POST", "preview"),
                 ("/api/tasks/task/media/apply", {"preview_token": "p", "confirm_move": True}, "POST", "apply"),
                 ("/api/media/jobs/job", None, "GET", "job_status")]
        for path, payload, method, name in cases:
            with self.subTest(path=path), patch.object(web.normal_media_service, name, Mock(), create=True) as service:
                code, _ = await self.request(path, payload, method, authenticated=False)
                self.assertEqual(code, 401)
                service.assert_not_called()

    async def test_preview_and_apply_service_dispatch(self):
        preview = {"preview_token": "p", "output_dir": "/shows/Show", "kind": "tv", "title": "Show",
                   "files": [{"source": "/downloads/one.mkv", "destination": "/shows/Show/one.mkv"}],
                   "skipped": ["sample.mkv"], "source_preserved": False, "operation": "move", "source_removed_after_verification": True}
        cases = [("preview", {"search_token": "s", "index": 2}, ("s", 2), preview),
                 ("apply", {"preview_token": "p", "confirm_move": True}, ("p",), {"job_id": "job", "status": "running"})]
        for name, payload, args, result in cases:
            with self.subTest(name=name), patch.object(web.normal_media_service, name, AsyncMock(return_value=result), create=True) as service:
                code, data = await self.request(f"/api/tasks/task/media/{name}", payload)
                self.assertEqual(code, 200)
                self.assertEqual(data, {"ok": True, "data": result})
                service.assert_awaited_once_with(web.app_core, "task", *args)

    async def test_job_status_is_synchronous_and_preserves_all_states(self):
        for result in [{"status": "running"}, {"status": "done", "result": {"output_dir": "/movies/Movie"}}, {"status": "error", "error": "no space"}]:
            with self.subTest(result=result), patch.object(web.normal_media_service, "job_status", Mock(return_value=result), create=True) as service:
                code, data = await self.request("/api/media/jobs/job-42", method="GET")
                self.assertEqual(code, 200)
                self.assertEqual(data, {"ok": True, "data": result})
                service.assert_called_once_with("job-42")

    async def test_token_and_index_validation(self):
        cases = {"preview": [{}, {"index": 0}, {"search_token": "s"}, {"search_token": "", "index": 0},
                              {"search_token": "s", "index": -1}, {"search_token": "s", "index": True},
                              {"search_token": "s", "index": "0"}, {"search_token": "s", "index": 0.5},
                              {"search_token": "s", "index": 0, "output_dir": "/etc"}],
                 "apply": [{}, {"preview_token": ""}, {"preview_token": 12}, {"preview_token": None}, {"preview_token": "p", "source": "/etc"}]}
        for name, payloads in cases.items():
            for payload in payloads:
                with self.subTest(name=name, payload=payload), patch.object(web.normal_media_service, name, AsyncMock(), create=True) as service:
                    code, _ = await self.request(f"/api/tasks/task/media/{name}", payload)
                    self.assertEqual(code, 422)
                    service.assert_not_called()

    async def test_preview_apply_and_status_value_errors(self):
        for name, payload in [("preview", {"search_token": "s", "index": 0}), ("apply", {"preview_token": "p", "confirm_move": True})]:
            with self.subTest(name=name), patch.object(web.normal_media_service, name, AsyncMock(side_effect=ValueError("expired token")), create=True):
                code, data = await self.request(f"/api/tasks/task/media/{name}", payload)
                self.assertEqual(code, 400)
                self.assertEqual(data["detail"], "expired token")
        with patch.object(web.normal_media_service, "job_status", Mock(side_effect=ValueError("unknown job")), create=True):
            code, data = await self.request("/api/media/jobs/missing", method="GET")
            self.assertEqual(code, 400)
            self.assertEqual(data["detail"], "unknown job")


    async def test_output_settings_payload_and_routes_preserve_fields(self):
        fields = {"shows_output_path": "/custom/shows", "movies_output_path": "/custom/movies"}
        public = {**fields, "deepl_api_key_set": False, "google_translate_api_key_set": False,
                  "azure_translate_key_set": False}
        self.assertTrue(set(fields).issubset(web.SettingsPayload.model_fields))
        self.assertNotIn("shows_output_path", web.SettingsPayload().model_dump(exclude_none=True))
        with patch.object(web.app_core, "save_settings", AsyncMock(return_value=fields), create=True) as save:
            code, data = await self.request("/api/settings", fields)
            self.assertEqual(code, 200)
            self.assertEqual(data, {"ok": True, "data": public})
            save.assert_awaited_once_with(fields)
        with patch.object(web.app_core, "get_settings", AsyncMock(return_value=fields), create=True):
            code, data = await self.request("/api/settings", method="GET")
            self.assertEqual(code, 200)
            self.assertEqual(data["data"], public)


if __name__ == "__main__":
    unittest.main()

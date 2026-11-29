"""Downloader web links must target a UI, not an RPC endpoint or credentials."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DownloaderWebUiTests(unittest.TestCase):
    def resolve(self, settings):
        module_path = ROOT / "downloader_webui.py"
        self.assertTrue(module_path.exists(), "downloader Web UI URL resolver is missing")
        spec = importlib.util.spec_from_file_location("downloader_webui", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.downloader_webui_url(settings)

    def test_selected_client_gopeed_and_qbittorrent(self):
        settings = {
            "download_client": "qbittorrent",
            "gopeed_url": "http://nas:9999/api/v1",
            "qbittorrent_url": "https://nas.example/qbt/",
        }
        self.assertEqual(self.resolve(settings), "https://nas.example/qbt/")
        settings["download_client"] = "gopeed"
        self.assertEqual(self.resolve(settings), "http://nas:9999/")
        settings["gopeed_url"] = "https://nas.example/gopeed/api/v1/"
        self.assertEqual(self.resolve(settings), "https://nas.example/gopeed/")
        settings.update(download_client="qbittorrent", qbittorrent_url="http://nas:8080/qbt/api/v2")
        self.assertEqual(self.resolve(settings), "http://nas:8080/qbt/")

    def test_explicit_webui_and_aria2_rpc_are_distinct(self):
        with self.assertRaisesRegex(ValueError, "Aria2"):
            self.resolve({"download_client": "aria2", "aria2_url": "http://nas:6800/jsonrpc"})
        for client in ("aria2", "gopeed", "qbittorrent"):
            with self.subTest(client=client):
                self.assertEqual(self.resolve({"download_client": client, f"{client}_webui_url": "https://ui.example/app/#!/downloading"}), "https://ui.example/app/#!/downloading")
        with self.assertRaises(ValueError):
            self.resolve({"download_client": "aria2", "aria2_webui_url": "http://nas:6800/jsonrpc"})

    def test_unsafe_or_invalid_urls_never_open(self):
        for url in ("", "javascript:alert(1)", "file:///etc/passwd", "//example.com", "http://", "https://user:secret@nas/", "http://nas:bad/", "http://nas/\nheader"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.resolve({"download_client": "qbittorrent", "qbittorrent_url": url})
        with self.assertRaises(ValueError):
            self.resolve({"download_client": "other", "other_url": "https://example.com"})
        self.assertEqual(self.resolve({"download_client": "gopeed", "gopeed_url": "https://nas/proxy/api/v1?token=secret#secret"}), "https://nas/proxy/")


if __name__ == "__main__":
    unittest.main()

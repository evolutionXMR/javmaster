import unittest

import app_core


class JellyfinAuthHeaderTests(unittest.TestCase):
    def test_api_key_uses_jellyfin_12_authorization_header(self):
        headers = app_core.jellyfin_headers({"api_key": "test-key"})

        self.assertEqual(headers["Authorization"], 'MediaBrowser Token="test-key"')
        self.assertNotIn("X-Emby-Token", headers)

    def test_no_authorization_header_without_api_key(self):
        headers = app_core.jellyfin_headers({"api_key": ""})

        self.assertEqual(headers, {"Accept": "application/json"})


if __name__ == "__main__":
    unittest.main()

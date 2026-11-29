import unittest
from pathlib import Path


WEB_SOURCE = Path(__file__).resolve().parents[1] / "web.py"


class BulkScrapeUiTests(unittest.TestCase):
    def test_button_is_before_clear_button(self):
        source = WEB_SOURCE.read_text(encoding="utf-8")
        bulk_button = 'id="scrapeAllDoneBtn"'
        clear_button = 'id="clearDoneBtn"'

        self.assertIn(bulk_button, source)
        self.assertLess(source.index(bulk_button), source.index(clear_button))
        self.assertIn('onclick="scrapeAllDoneTasks()"', source)

    def test_tasks_run_sequentially_and_failures_are_reported(self):
        source = WEB_SOURCE.read_text(encoding="utf-8")

        self.assertIn("async function scrapeAllDoneTasks()", source)
        self.assertIn("for(const task of tasks)", source)
        self.assertIn("failed.push", source)
        self.assertIn("bulkScrapeSummary", source)
        self.assertIn("showDownloadsPage(page)", source)
        self.assertIn("scrapeAllDoneBtn').style.display=page==='done'", source)


if __name__ == "__main__":
    unittest.main()

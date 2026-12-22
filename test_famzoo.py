"""Offline export parsing and filter-selection tests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from famzoo import FamZooScraper


class ExportInputTests(unittest.TestCase):
    def setUp(self):
        self.scraper = FamZooScraper("test", "test", "stub", "card")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.csv = Path(directory.name) / "export.csv"

    def test_valid_empty_and_pending_exports_remain_empty(self):
        for contents in ("\ufeffTransaction Date,Description,Memo,Amount\n",
                         "Transaction Date,Description,Amount\n11/20/2026,PENDING,0\n"):
            with self.subTest(contents=contents):
                self.csv.write_text(contents)
                self.assertEqual(self.scraper._parse_csv_file(str(self.csv)), [])

    def test_invalid_export_cannot_return_empty_or_partial_success(self):
        header = "Transaction Date,Description,Memo,Amount\n"
        for contents in ("Please sign in again\n", "", header + "11/20/2026,VALID,,-5\nboop,BAD,,invalid\n",
                         header + "11/20/2026,BAD,,NaN\n"):
            with self.subTest(contents=contents):
                self.csv.write_text(contents)
                with self.assertRaisesRegex(ValueError, "FamZoo CSV"):
                    self.scraper._parse_csv_file(str(self.csv))

    def test_missing_go_control_never_downloads(self):
        self.scraper._session_id = "stub"
        self.scraper._page = Mock()
        option = Mock()
        option.inner_text.return_value = "test card"
        self.scraper._page.query_selector_all.return_value = [option]
        self.scraper._page.query_selector.return_value = None
        self.scraper._download_and_parse_csv = Mock()
        self.scraper._stop_browser = Mock()
        with self.assertRaisesRegex(ValueError, "Could not apply"):
            self.scraper.get_transactions()
        self.scraper._download_and_parse_csv.assert_not_called()

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ozon_app.excel_reader import ReportFormatError, _validate_json_file, _validate_pdf_file, _validate_xlsx_file
from ozon_app.seller_finance_import import parse_finance_source


class InputFileLimitTests(unittest.TestCase):
    def test_rejects_non_xlsx_and_corrupt_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.xlsx"
            path.write_bytes(b"not an xlsx archive")
            with self.assertRaises(ReportFormatError):
                _validate_xlsx_file(path)

    def test_rejects_xlsx_over_compressed_size_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.xlsx"
            path.write_bytes(b"x" * 11)
            with patch("ozon_app.excel_reader.MAX_XLSX_FILE_SIZE", 10):
                with self.assertRaises(ReportFormatError):
                    _validate_xlsx_file(path)

    def test_rejects_xlsx_with_excessive_uncompressed_content(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.xlsx"
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("[Content_Types].xml", b"x" * 128)
                archive.writestr("xl/workbook.xml", b"x" * 128)
            with patch("ozon_app.excel_reader.MAX_XLSX_UNCOMPRESSED_SIZE", 100):
                with self.assertRaises(ReportFormatError):
                    _validate_xlsx_file(path)

    def test_rejects_oversized_json_before_parsing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "finance.json"
            path.write_bytes(b"x" * 11)
            with patch("ozon_app.excel_reader.MAX_JSON_FILE_SIZE", 10):
                with self.assertRaises(ReportFormatError):
                    _validate_json_file(path)

    def test_rejects_deeply_nested_finance_json_without_crashing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "finance.json"
            path.write_text("[" * 1200 + "]" * 1200, encoding="utf-8")
            with self.assertRaises(ReportFormatError):
                parse_finance_source(path)

    def test_rejects_empty_and_oversized_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.pdf"
            path.write_bytes(b"")
            with self.assertRaises(ReportFormatError):
                _validate_pdf_file(path)
            path.write_bytes(b"x" * 11)
            with patch("ozon_app.excel_reader.MAX_PDF_FILE_SIZE", 10):
                with self.assertRaises(ReportFormatError):
                    _validate_pdf_file(path)


if __name__ == "__main__":
    unittest.main()

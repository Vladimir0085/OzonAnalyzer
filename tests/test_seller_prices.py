from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from openpyxl import Workbook

from ozon_app.database import Database
from ozon_app.price_monitor_storage import latest_prices, price_events, save_snapshots
from ozon_app.seller_credentials import forget_credentials, load_credentials, save_credentials
from ozon_app.seller_prices import (
    PRICE_RETRY_DELAYS, SELLER_API_TIMEOUT, SELLER_PRICE, SITE_PRICE, PriceSnapshot, SellerCredentials,
    SellerConnectionError, SellerPriceClient, SellerPriceError, SellerRateLimitError, parse_site_prices,
)


PRICE_URL = "https://api-seller.ozon.ru/v5/product/info/prices"
PRODUCTS_URL = "https://api-seller.ozon.ru/v1/report/products/create"
REPORT_URL = "https://api-seller.ozon.ru/v1/report/info"
FILE_URL = "https://cdn1.ozone.ru/sample/report.csv"
ARTICLE = "ГС16151"


def item(article, price, seller_promo=0, currency="RUB"):
    return {"offer_id": article, "price": {
        "price": price, "marketing_seller_price": seller_promo, "currency_code": currency,
    }}


class SellerPriceClientTests(unittest.TestCase):
    def setUp(self):
        self.client = SellerPriceClient(SellerCredentials("42", "temporary-test-key"))

    def test_collects_seller_and_site_prices_as_separate_observations(self):
        responses = [
            (PRICE_URL, {"cursor": "next", "items": [item(ARTICLE, "220.00", 215.50)]}),
            (PRICE_URL, {"cursor": "", "items": [item("БРГС16201", "290.00"), item("other", "100", currency="KZT")]}),
            (PRODUCTS_URL, {"result": {"code": "report-code"}}),
            (REPORT_URL, {"result": {"status": "waiting"}}),
            (REPORT_URL, {"result": {"status": "success", "file": FILE_URL}}),
            (FILE_URL, (
                'Отчёт по товарам\r\nАртикул;Цена на сайте, ₽;Зачёркнутая цена, ₽\r\n'
                f'{ARTICLE};"198,45";300\r\nБРГС16201;;360\r\n'.encode("utf-8-sig")
            )),
        ]

        def route(request, *, timeout):
            expected_url, response = responses.pop(0)
            self.assertEqual(request.full_url, expected_url)
            self.assertEqual(request.has_header("Api-key"), expected_url != FILE_URL)
            if request.full_url == PRICE_URL:
                data = json.loads(request.data)
                self.assertEqual(data["cursor"], "next" if len(responses) == 4 else "")
            return io.BytesIO(response if isinstance(response, bytes) else json.dumps(response).encode())

        with patch.object(self.client._opener, "open", side_effect=route), patch("ozon_app.seller_prices.time.sleep"):
            result = self.client.sync()
        self.assertEqual(responses, [])
        self.assertEqual(result.site_error, "")
        self.assertEqual(
            [(s.kind, s.prices) for s in result.snapshots],
            [(SELLER_PRICE, {ARTICLE: 21550, "БРГС16201": 29000}), (SITE_PRICE, {ARTICLE: 19845})],
        )

    def test_site_report_error_keeps_seller_snapshot_and_never_downloads_foreign_link(self):
        responses = [
            {"items": [item(ARTICLE, 220)], "cursor": ""},
            {"result": {"code": "report-code"}},
            {"result": {"status": "success", "file": "https://ozone.ru.example.com/report.csv"}},
        ]
        with patch.object(self.client._opener, "open", side_effect=[
            io.BytesIO(json.dumps(response).encode()) for response in responses
        ]) as request:
            result = self.client.sync()
        self.assertEqual(request.call_count, 3)
        self.assertEqual(result.snapshots[0].prices, {ARTICLE: 22000})
        self.assertEqual(len(result.snapshots), 1)
        self.assertIn("не принадлежит Ozon", result.site_error)

    def test_bad_credentials_error_does_not_expose_secret(self):
        error = HTTPError(PRICE_URL, 403, "temporary-test-key", {}, None)
        with patch.object(self.client._opener, "open", side_effect=error):
            with self.assertRaisesRegex(SellerPriceError, r"отказал в доступе") as exc:
                self.client.sync()
        self.assertNotIn("temporary-test-key", str(exc.exception))

    def test_rate_limit_keeps_the_wait_from_the_response(self):
        headers = Message()
        headers["retry-after"] = "7"
        error = HTTPError(PRICE_URL, 429, "temporary-test-key", headers, None)
        with patch.object(self.client._opener, "open", side_effect=error):
            with self.assertRaises(SellerRateLimitError) as exc:
                self.client.sync()
        self.assertEqual(exc.exception.retry_after, 7)
        self.assertNotIn("temporary-test-key", str(exc.exception))

    def test_price_transport_allows_slow_tls_and_reports_connection_error_safely(self):
        with patch.object(self.client._opener, "open", side_effect=TimeoutError("read timed out")) as request:
            with self.assertRaisesRegex(SellerConnectionError, "Не удалось связаться"):
                self.client.sync()
        self.assertEqual(SELLER_API_TIMEOUT, 30)
        self.assertEqual(request.call_args.kwargs["timeout"], 30)
        self.assertNotIn("temporary-test-key", str(request.call_args))

    def test_site_report_transient_error_retries_only_report_not_seller_prices(self):
        waits = []
        seller = patch.object(self.client, "fetch_seller_prices", return_value={ARTICLE: 22000})
        site = patch.object(
            self.client, "fetch_site_prices",
            side_effect=[SellerConnectionError("timeout"), {ARTICLE: 19845}],
        )
        with seller as fetch_seller, site as fetch_site, patch("ozon_app.seller_accrual_period.sleep"):
            result = self.client.sync(waiting=waits.append)
        fetch_seller.assert_called_once()
        self.assertEqual(fetch_site.call_count, 2)
        self.assertEqual(waits, [PRICE_RETRY_DELAYS[0]])
        self.assertEqual(result.site_error, "")
        self.assertEqual([(s.kind, s.prices) for s in result.snapshots],
                         [(SELLER_PRICE, {ARTICLE: 22000}), (SITE_PRICE, {ARTICLE: 19845})])

    def test_site_report_permanent_connection_failure_keeps_seller_snapshot_after_retries(self):
        seller = patch.object(self.client, "fetch_seller_prices", return_value={ARTICLE: 22000})
        site = patch.object(self.client, "fetch_site_prices", side_effect=SellerConnectionError("timeout"))
        with seller as fetch_seller, site as fetch_site, patch("ozon_app.seller_accrual_period.sleep"):
            result = self.client.sync()
        fetch_seller.assert_called_once()
        self.assertEqual(fetch_site.call_count, len(PRICE_RETRY_DELAYS) + 1)
        self.assertEqual(result.snapshots[0].prices, {ARTICLE: 22000})
        self.assertEqual(len(result.snapshots), 1)
        self.assertEqual(result.site_error, "timeout")


class SitePriceReportTests(unittest.TestCase):
    def test_reads_xlsx_with_title_and_currency_suffix(self):
        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet("Товары")
        sheet.append(["Отчёт по товарам"])
        sheet.append(["Артикул", "SKU", "Цена на сайте, ₽", "Зачёркнутая цена, ₽"])
        sheet.append(["SAMPLE-001", 1001, "208,50", "560,00"])
        sheet.append(["SAMPLE-002", 1002, 192.25, "507,00"])
        sheet.append(["SAMPLE-003", 1003, None, "601,00"])
        empty = io.BytesIO()
        workbook.save(empty)
        self.assertEqual(parse_site_prices(empty.getvalue()), {"SAMPLE-001": 20850, "SAMPLE-002": 19225})

    def test_does_not_guess_from_sellers_price_or_order_amount(self):
        contents = "Артикул;Предельная цена, ₽;Цена реализации, ₽\nSAMPLE-001;220;207"
        with self.assertRaisesRegex(SellerPriceError, "не найдена пара колонок"):
            parse_site_prices(contents.encode("utf-8"))

    def test_reads_existing_csv_without_title_or_currency_suffix(self):
        contents = "Артикул;Цена на сайте;Зачёркнутая цена\nSAMPLE-001;215,10;500"
        self.assertEqual(parse_site_prices(contents.encode("utf-8")), {"SAMPLE-001": 21510})


class PriceMonitorStorageTests(unittest.TestCase):
    def test_records_changes_without_duplicates_or_crossing_accounts(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "test.db")
            # Restore data from older versions where this table did not exist.
            with database.transaction() as connection:
                connection.execute("DROP TABLE ozon_price_observations")
            database = Database(database.path)

            def push(account, day, seller, site=None):
                stamp = f"2026-12-{day:02d}T04:00:00+00:00"
                snapshots = [PriceSnapshot(SELLER_PRICE, stamp, {ARTICLE: seller})]
                if site:
                    snapshots.append(PriceSnapshot(SITE_PRICE, stamp, {ARTICLE: site}))
                return save_snapshots(database, account, tuple(snapshots))

            self.assertEqual(push("42", 4, 21100, 19000), (2, 0))
            self.assertEqual(push("42", 5, 22000), (0, 1))
            self.assertEqual(push("42", 6, 22000), (0, 0))
            self.assertEqual(push("42", 3, 17000), (0, 0))
            self.assertEqual(push("43", 6, 45000), (1, 0))
            history = price_events(database, "42", ARTICLE)
            self.assertEqual(len(history), 3)
            self.assertEqual((history[0]["previous_kopecks"], history[0]["price_kopecks"]), (21100, 22000))
            self.assertEqual(history[0]["observed_at"][:10], "2026-12-05")
            self.assertEqual(history[0]["confirmed_at"][:10], "2026-12-06")
            current = {row["kind"]: row["price_kopecks"] for row in latest_prices(database, "42")}
            self.assertEqual(current, {SELLER_PRICE: 22000, SITE_PRICE: 19000})

    def test_corrupt_or_unavailable_credential_blob_is_treated_as_disconnected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.dat"
            with patch("ozon_app.seller_credentials.credentials_path", return_value=path), \
                 patch("ozon_app.seller_credentials.sys.platform", "win32"):
                path.write_bytes(b"encrypted")
                with patch("ozon_app.seller_credentials._dpapi", return_value=b"not-json"):
                    self.assertIsNone(load_credentials())
                path.write_bytes(b"encrypted")
                with patch("ozon_app.seller_credentials._dpapi", side_effect=OSError("DPAPI failure")):
                    self.assertIsNone(load_credentials())
                path.write_bytes(b"encrypted")
                with patch("ozon_app.seller_credentials._dpapi", return_value=b'{"client_id":"42"}'):
                    self.assertIsNone(load_credentials())
                for payload in (
                    b'{"client_id":42,"api_key":"not-a-key"}',
                    b'{"client_id":"42","api_key":[]}',
                ):
                    with patch("ozon_app.seller_credentials._dpapi", return_value=payload):
                        self.assertIsNone(load_credentials())

    @unittest.skipUnless(sys.platform == "win32", "DPAPI is provided by Windows")
    def test_windows_credentials_are_encrypted_and_removable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.dat"
            with patch("ozon_app.seller_credentials.credentials_path", return_value=path):
                credentials = SellerCredentials("42", "temporary-test-key")
                self.assertIsNone(load_credentials())
                save_credentials(credentials)
                self.assertNotIn(b"temporary-test-key", path.read_bytes())
                self.assertEqual(load_credentials(), credentials)
                forget_credentials()
                self.assertIsNone(load_credentials())

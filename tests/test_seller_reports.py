from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ozon_app.seller_prices import SellerCredentials, SellerPriceError
from ozon_app.seller_reports import SellerReportSnapshot, SellerReportsClient, save_snapshot


DAY = date(2026, 11, 20)
FILE_URL = "https://cdn1.ozone.ru/report/postings.csv"
CSV = ("Номер отправления;Артикул;Принят в обработку;Оплачено покупателем\r\n"
       "1-2-3;TEST-1;2026-11-20 13:00:00;120.50\r\n").encode("utf-8-sig")


class SellerReportsClientTests(unittest.TestCase):
    def setUp(self):
        self.client = SellerReportsClient(SellerCredentials("42", "test-key"))

    def test_orders_download_uses_moscow_day_and_keeps_csv_unchanged(self):
        for kind in ("orders_fbo", "orders_fbs"):
            with self.subTest(kind=kind):
                responses = [
                    {"result": {"code": "report-test"}},
                    {"result": {"status": "processing"}},
                    {"result": {"status": "success", "file": FILE_URL}},
                ]
                requests = []

                def receive(request, *, timeout):
                    requests.append(request)
                    if request.full_url == FILE_URL:
                        return io.BytesIO(CSV)
                    return io.BytesIO(json.dumps(responses.pop(0)).encode())

                with patch.object(self.client._opener, "open", side_effect=receive), patch("ozon_app.seller_reports.time.sleep"):
                    report = self.client.fetch_report(kind, DAY)

                self.assertEqual(report, SellerReportSnapshot(kind, DAY, CSV, 1))
                self.assertTrue(requests[0].has_header("Api-key"))
                self.assertFalse(requests[-1].has_header("Api-key"))
                self.assertEqual(requests[1].full_url.split(".ru", 1)[1], "/v1/report/info")
                filt = json.loads(requests[0].data)["filter"]
                self.assertEqual(filt, {
                    "processed_at_from": "2026-11-19T21:00:00.000Z",
                    "processed_at_to": "2026-11-20T20:59:59.999Z",
                    "delivery_schema": [kind.removeprefix("orders_")],
                })

    def test_orders_moscow_midnight_and_last_millisecond_boundaries_across_month(self):
        moscow = timezone(timedelta(hours=3))
        with patch.object(self.client, "_post", side_effect=[
                {"result": {"code": "report-boundary"}},
                {"result": {"status": "success", "file": FILE_URL}},
            ]) as post, patch.object(self.client, "_download", return_value=CSV):
            self.client.fetch_orders_period("orders_fbs", date(2026, 11, 29), date(2026, 12, 1))
        filt = post.call_args_list[0].args[1]["filter"]
        self.assertEqual(filt["processed_at_from"], "2026-11-28T21:00:00.000Z")
        self.assertEqual(filt["processed_at_to"], "2026-12-01T20:59:59.999Z")
        start = datetime.fromisoformat(filt["processed_at_from"].replace("Z", "+00:00")).astimezone(moscow)
        end = datetime.fromisoformat(filt["processed_at_to"].replace("Z", "+00:00")).astimezone(moscow)
        # Начало 29.11 по Москве; полночь 02.12 уже не входит в диапазон.
        self.assertEqual(start, datetime(2026, 11, 29, 0, 0, 0, tzinfo=moscow))
        self.assertEqual(end, datetime(2026, 12, 1, 23, 59, 59, 999000, tzinfo=moscow))
        self.assertEqual(end + timedelta(milliseconds=1), datetime(2026, 12, 2, 0, 0, 0, tzinfo=moscow))
        # 00:00:00.000 ровно принадлежит новому московскому дню, а не предыдущему.
        prev_end = datetime.fromisoformat("2026-11-28T20:59:59.999Z".replace("Z", "+00:00")).astimezone(moscow)
        self.assertEqual(prev_end + timedelta(milliseconds=1), start)

    def test_invalid_csv_is_not_reported_as_a_success(self):
        with patch.object(self.client, "_post", side_effect=[
            {"result": {"code": "test"}},
            {"result": {"status": "success", "file": FILE_URL}},
        ]), patch.object(self.client, "_download", return_value=CSV + b"truncated"):
            with self.assertRaisesRegex(SellerPriceError, "неполную строку"):
                self.client.fetch_report("orders_fbs", DAY)

    def test_collects_every_accrual_page_and_type_dictionary(self):
        first = {"accruals": [{"type_id": 31, "amount": 120.45}], "last_id": "next"}
        second = {"accruals": [{"type_id": 36, "amount": -22}], "last_id": ""}
        types = {"types": [{"id": 31, "name": "Тест начисления"}]}
        with patch.object(self.client, "_post", side_effect=[first, second, types]) as post:
            report = self.client.fetch_report("accruals", DAY)

        self.assertEqual(post.call_args_list[0].args, (
            "/v1/finance/accrual/by-day", {"date": "2026-11-20", "last_id": ""},
        ))
        self.assertEqual(post.call_args_list[1].args[1]["last_id"], "next")
        self.assertEqual(post.call_args_list[2].args[0], "/v1/finance/accrual/types")
        self.assertEqual(report.rows, 2)
        payload = json.loads(report.contents)
        self.assertEqual(payload["pages"], [first, second])
        self.assertEqual(payload["accrual_types_response"], types)

    def test_rejects_interrupted_or_repeated_accrual_page(self):
        first = {"accruals": [{"type_id": 31}], "last_id": "next"}
        for invalid in (first, {"accruals": []}, SellerPriceError("сбой запроса")):
            with self.subTest(invalid=invalid):
                with patch.object(self.client, "_post", side_effect=[first, invalid]):
                    with self.assertRaises(SellerPriceError):
                        self.client.fetch_report("accruals", DAY)

    def test_marketplace_buyout_response_is_bound_to_requested_day(self):
        with patch.object(self.client, "_post", return_value={"products": []}) as post:
            result = self.client.fetch_report("buyouts", DAY)
        post.assert_called_once_with(
            "/v1/finance/products/buyout", {"date_from": "2026-11-20", "date_to": "2026-11-20"},
        )
        self.assertEqual(result.rows, 0)
        self.assertEqual(json.loads(result.contents)["response"], {"products": []})


class SellerReportStorageTests(unittest.TestCase):
    def test_repeat_updates_one_snapshot_and_failed_write_leaves_it_intact(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db_path = root / "accounting.db"
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("CREATE TABLE accounting (income INTEGER)")
                connection.execute("INSERT INTO accounting VALUES (500)")
                connection.commit()
                first, replaced = save_snapshot(root, "42", SellerReportSnapshot("orders_fbs", DAY, CSV, 1))
                self.assertFalse(replaced)
                self.assertEqual(first.read_bytes(), CSV)
                extra = SellerReportSnapshot("orders_fbs", DAY, CSV + b"new\r\n", 2)
                second, replaced = save_snapshot(root, "42", extra)
                self.assertTrue(replaced)
                self.assertEqual(second, first)
                self.assertEqual(second.read_bytes(), extra.contents)
                with patch("ozon_app.seller_reports.os.replace", side_effect=PermissionError):
                    with self.assertRaises(PermissionError):
                        save_snapshot(root, "42", SellerReportSnapshot("orders_fbs", DAY, CSV, 1))
                self.assertEqual(list(first.parent.iterdir()), [first])
                self.assertEqual(first.read_bytes(), extra.contents)
                other, _ = save_snapshot(root, "43", SellerReportSnapshot("orders_fbs", DAY, CSV, 1))
                self.assertNotEqual(first, other)
                self.assertEqual(connection.execute("SELECT income FROM accounting").fetchone(), (500,))
            finally:
                connection.close()

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from ozon_app.seller_accrual_period import download_accrual_period, plan_accrual_period
from ozon_app.seller_prices import SellerCredentials, SellerPriceError
from ozon_app.seller_reports import SellerReportSnapshot, SellerReportsClient, account_folder, save_snapshot


def snapshot(day, *, fetched=None, last_id="", records=()):
    if fetched is None:
        fetched = datetime.combine(day + timedelta(days=1), datetime.min.time(), timezone.utc)
    data = {
        "report": "accruals",
        "date": day.isoformat(),
        "source": "/v1/finance/accrual/by-day",
        "downloaded_at_utc": fetched.isoformat(),
        "pages": [{"accruals": list(records), "last_id": last_id}],
    }
    return SellerReportSnapshot("accruals", day, json.dumps(data).encode(), len(records))


class AccrualPeriodTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.client_id = "42"
        self.folder = account_folder(self.root, self.client_id)

    def test_new_year_updates_current_month_and_fills_every_gap(self):
        today = date(2027, 1, 2)
        for day in range(1, 32):
            if day != 6:
                save_snapshot(self.root, self.client_id, snapshot(date(2026, 12, day)))
        # A saved report captured before the day finished is still provisional.
        end = date(2026, 12, 31)
        save_snapshot(self.root, self.client_id, snapshot(
            end, fetched=datetime(2026, 12, 31, 18, tzinfo=timezone.utc),
        ))
        # A corrupt partial response is not evidence that the whole day was downloaded.
        save_snapshot(self.root, self.client_id, snapshot(date(2026, 12, 10), last_id="still more"))
        save_snapshot(self.root, self.client_id, snapshot(date(2027, 1, 1)))
        plan = plan_accrual_period(self.root, self.client_id, today)
        self.assertEqual(plan.current, (date(2027, 1, 1), today))
        self.assertEqual(plan.previous_missing, (date(2026, 12, 6), date(2026, 12, 10), end))
        self.assertEqual(plan.days, plan.previous_missing + plan.current)
        # A successfully saved closed day with zero accruals is present.
        self.assertNotIn(date(2026, 12, 2), plan.days)
        self.assertEqual(len(plan_accrual_period(self.root, "43", today).previous_missing), 31)

    def test_error_keeps_successful_days_and_carries_gap_into_later_month(self):
        for day in range(1, 31):
            save_snapshot(self.root, self.client_id, snapshot(date(2026, 11, day)))
        first = date(2026, 12, 1)
        failed = date(2026, 12, 2)
        third = date(2026, 12, 3)
        old, _ = save_snapshot(self.root, self.client_id, snapshot(
            failed, fetched=datetime(2026, 12, 2, 10, tzinfo=timezone.utc),
        ))
        old_bytes = old.read_bytes()

        client = Mock(spec=SellerReportsClient)
        client.fetch_report.side_effect = [snapshot(first), SellerPriceError("ограничение API")]
        result = download_accrual_period(client, self.root, self.client_id, third)
        self.assertEqual(result.saved, 1)
        self.assertEqual(result.failed_on, failed)
        self.assertEqual(old.read_bytes(), old_bytes)
        self.assertFalse((self.folder / third.isoformat() / "accruals.json").exists())

        later = plan_accrual_period(self.root, self.client_id, date(2027, 2, 2))
        self.assertEqual(later.older_missing, (failed, third))

    def test_repeat_updates_one_file_per_day_and_zero_reports_count(self):
        today = date(2027, 1, 1)
        for day in range(1, 32):
            save_snapshot(self.root, self.client_id, snapshot(date(2026, 12, day)))
        client = Mock(spec=SellerReportsClient)
        client.fetch_report.return_value = snapshot(today, records=({"test": 1},))
        first = download_accrual_period(client, self.root, self.client_id, today)
        client.fetch_report.return_value = snapshot(today)
        second = download_accrual_period(client, self.root, self.client_id, today)
        self.assertEqual((first.saved, first.rows, second.saved, second.rows), (1, 1, 1, 0))
        day_folder = self.folder / today.isoformat()
        self.assertEqual(list(day_folder.iterdir()), [day_folder / "accruals.json"])
        self.assertEqual(json.loads((day_folder / "accruals.json").read_bytes())["pages"][0]["accruals"], [])
        self.assertFalse((self.folder / "pending_accrual_days.json").exists())


class AccrualBatchClientTests(unittest.TestCase):
    def test_financial_type_dictionary_is_loaded_once_per_client(self):
        client = SellerReportsClient(SellerCredentials("42", "unit-test-key"))
        empty = {"accruals": [], "last_id": ""}
        with patch.object(client, "_post", side_effect=[empty, {"types": []}, empty]) as post:
            client.fetch_report("accruals", date(2026, 11, 29))
            client.fetch_report("accruals", date(2026, 11, 30))
        self.assertEqual([request.args[0] for request in post.call_args_list], [
            "/v1/finance/accrual/by-day", "/v1/finance/accrual/types", "/v1/finance/accrual/by-day",
        ])

from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from ozon_app.models import Product
from ozon_app.seller_finance_import import accrual_rows
from ozon_app.seller_reports import SellerReportSnapshot, _ACCRUALS_DAY, _BUYOUTS, _json_report, save_snapshot
from ozon_app.seller_prices import (
    PriceSnapshot, PriceSyncResult, SELLER_PRICE, SellerConnectionError, SellerPriceError, SellerRateLimitError,
)
from ozon_app.seller_sync import OzonSyncResult, refresh_finance_history, refresh_ozon
from ozon_app.service import AppService, ImportSession
from ozon_app.excel_reader import parse_report

FIRST = date(2026, 12, 1)
SECOND = FIRST + timedelta(days=1)
MONEY = lambda amount: {"amount": str(amount), "currency": "RUB"}


class SellerStub:
    def __init__(self):
        self.fail_buyouts = set()
        self.inconsistent = set()
        self.orders = []
        self.buyout_calls = []
        self.limits = {}

    def sync(self):
        return PriceSyncResult((PriceSnapshot(SELLER_PRICE, "2026-12-02T12:00:00Z", {"POT": 20000}),))

    def fetch_report(self, kind, day):
        if kind == "accruals":
            charges = []
            if day == FIRST:
                charges = [{
                    "accrual_id": 647, "unit_number": "111-0001-1", "accrued_category": "POSTING",
                    "date": str(day), "total_amount": MONEY(151 if day not in self.inconsistent else 152),
                    "posting": {"products": [{
                        "sku": 123, "commission": {"sale_price": MONEY(160), "sale_commission": MONEY(-45),
                                                   "bonus": MONEY(35), "coinvestment": MONEY(15),
                                                   "seller_price": MONEY(105)},
                        "delivery": {"services": [{"type_id": 22, "accrued": MONEY(-14)}]},
                    }]},
                }, {
                    "accrual_id": 648, "unit_number": "111-0001-1", "accrued_category": "ITEM",
                    "date": str(day), "total_amount": MONEY(-3),
                    "item_fees": {"fees": [{"sku": 123, "fees": [{"type_id": 23, "accrued": MONEY(-3)}]}]},
                }]
            return _json_report(kind, day, _ACCRUALS_DAY, {
                "pages": [{"accruals": charges, "last_id": ""}],
                "accrual_types_response": {"accrual_types": [
                    {"id": 22, "name": "Логистика"}, {"id": 23, "name": "Эквайринг"},
                ]},
            }, len(charges))
        self.buyout_calls.append(day)
        if self.limits.get(day):
            raise SellerRateLimitError(self.limits[day].pop(0))
        if day in self.fail_buyouts:
            raise SellerPriceError("Ozon не вернул отчёт о выкупах.")
        items = []
        if day == FIRST:
            items = [{
                "offer_id": "POT", "sku": 123, "name": "Горшок", "buyout_price": 60,
                "posting_number": shipment, "amount": 60, "quantity": 1,
            } for shipment in ("111-0001-1", "111-0002-1")]
        return _json_report(kind, day, _BUYOUTS, {"response": {"products": items}}, len(items))

    def fetch_sku_products(self, skus):
        return {"123": ("POT", "Горшок")}

    def fetch_posting_details(self, postings):
        return [{"posting_number": "111-0001-1", "accruals": [
            {"sku": 123, "accrual_date": str(FIRST), "type_id": 69, "quantity": 2, "accrued": MONEY(-45)},
        ]}]

    def fetch_orders_period(self, kind, first, last):
        self.orders.append((kind, first, last))
        return SellerReportSnapshot(kind, last, b"header\n", 0)


class SellerSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = AppService(Path(tmp.name))
        self.service.db.save_product(Product("POT", "Горшок", 20, 10))
        self.client = SellerStub()
        self.credentials = SimpleNamespace(client_id="100")
        pause = patch("ozon_app.seller_accrual_period.sleep")
        self.sleep = pause.start()
        self.addCleanup(pause.stop)

    def update(self, today):
        return refresh_ozon(self.service, self.credentials, today, lambda _msg: None, client=self.client)

    def add_manual(self, first, last):
        source_path = self.service.paths["exports"] / "manual.xlsx"
        book = Workbook()
        book.active.append(["ID начисления", "Дата начисления", "Тип начисления", "Артикул", "SKU",
                            "Количество", "Предельная цена", "Сумма итого, руб."])
        for i, day in enumerate(sorted({first, last}), 1):
            book.active.append([str(i), day, "Сумма реализации", "POT", "123", 1, 40, 40])
        book.save(source_path)
        book.close()
        return self.service.complete_import(ImportSession([parse_report(source_path)], []))

    def test_updates_history_and_all_four_downloads_preserves_manual_month(self):
        old = self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        result = self.update(FIRST)
        self.assertFalse(result.errors)
        runs = self.service.db.list_runs()
        self.assertEqual([(r.period_start, r.period_end) for r in runs],
                         [("2026-11-01", "2026-11-30"), (str(FIRST), str(FIRST))])
        self.assertEqual(runs[0].id, old.run_id)
        new_id = runs[1].id
        self.assertIn("Ozon API", runs[1].report_name)
        report = self.service.db.load_calculation(new_id)
        self.assertEqual(report.products[0].units, 3)
        self.assertEqual(report.products[0].revenue_no_points, 220)
        self.assertEqual(report.products[0].acquiring, -3)
        self.assertEqual(report.products[0].financial_result, 208)
        self.assertEqual(report.already_accrued_realization_rows, 1)
        self.assertEqual({order[0] for order in self.client.orders}, {"orders_fbo", "orders_fbs"})
        archive = self.service.db.list_source_files(new_id)
        self.assertEqual({s["report_type"] for s in archive}, {"ACCRUAL", "REALIZATION"})
        self.service.db.save_manual_ceiling_price(new_id, "POT", 240)
        self.service.db.save_planned_price(new_id, "POT", 230)

        extended = self.update(SECOND)
        self.assertFalse(extended.errors)
        runs = self.service.db.list_runs()
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1].period_end, str(SECOND))
        extended_id = runs[1].id
        self.assertNotEqual(new_id, extended_id)
        self.assertEqual(self.service.db.planned_prices(extended_id), {"POT": 230})
        self.assertEqual(self.service.db.load_calculation(extended_id).products[0].manual_ceiling_price, 240)
        self.assertFalse(self.update(SECOND).errors)
        self.assertEqual(self.service.db.list_runs()[1].id, extended_id)
        self.service.recalculate_history()
        self.assertEqual(self.service.db.list_runs()[1].period_end, str(SECOND))

    def test_failed_buyout_and_inconsistent_total_do_not_replace_a_previous_run(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        self.assertFalse(self.update(FIRST).errors)
        old_id = self.service.db.list_runs()[-1].id
        self.client.fail_buyouts.add(SECOND)
        self.assertTrue(self.update(SECOND).errors)
        self.assertEqual(self.service.db.list_runs()[-1].id, old_id)
        self.client.fail_buyouts.clear()
        self.client.inconsistent.add(FIRST)
        self.assertTrue(any("не совпала" in text for text in self.update(SECOND).errors))
        self.assertEqual(self.service.db.list_runs()[-1].id, old_id)

    def test_paused_buyout_retries_missed_day_and_creates_the_december_run(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        self.client.limits[SECOND] = ["50"]
        first = refresh_ozon(self.service, self.credentials, SECOND, lambda _msg: None,
                             client=self.client, cancelled=lambda: self.sleep.called and self.sleep.call_count > 4)
        self.assertTrue(first.cancelled)
        self.assertEqual(self.client.buyout_calls, [FIRST, SECOND])
        self.assertEqual(len(self.service.db.list_runs()), 1)
        self.client.buyout_calls.clear()
        self.sleep.reset_mock()
        self.client.limits[SECOND] = ["50"]
        messages = []
        second_day_ticks = []
        fetch = self.client.fetch_report

        def observed(kind, day):
            if kind == "buyouts" and day == SECOND:
                second_day_ticks.append(self.sleep.call_count)
            return fetch(kind, day)

        with patch.object(self.client, "fetch_report", side_effect=observed):
            second = refresh_ozon(self.service, self.credentials, SECOND, messages.append, client=self.client)
        self.assertFalse(second.errors)
        self.assertTrue(any("02.12.2026" in m and "через 50 сек" in m for m in messages))
        self.assertEqual(second_day_ticks, [0, 200])
        self.assertEqual(self.client.buyout_calls[:2], [SECOND, SECOND])
        self.assertNotIn(FIRST, self.client.buyout_calls)
        self.assertEqual(self.service.db.list_runs()[-1].period_end, str(SECOND))

    def test_connection_error_in_prices_does_not_stop_refresh(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        recovered = self.client.sync()
        with patch.object(self.client, "sync", side_effect=[SellerConnectionError("timeout"), recovered]) as sync:
            result = self.update(FIRST)
        self.assertFalse(result.errors)
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(self.service.db.list_runs()[-1].period_end, str(FIRST))

    def test_december_accrual_uses_final_commission_without_double_counting(self):
        payload = json.loads(self.client.fetch_report("accruals", FIRST).contents)
        commission = payload["pages"][0]["accruals"][0]["posting"]["products"][0]["commission"]
        commission["commission"] = MONEY(-45)
        for tariff in (None, MONEY(-80)):
            with self.subTest(tariff=tariff):
                commission["sale_commission"] = tariff
                rows = accrual_rows([payload], {"123": ("POT", "Горшок")},
                                    self.client.fetch_posting_details([]), "sample.json")
                charged = [row.amount for row in rows if row.accrual_type == "Вознаграждение за продажу"]
                self.assertEqual(charged, [-45])
                self.assertEqual(sum(row.amount for row in rows), 148)

    def test_manual_partial_period_gets_only_uncovered_days(self):
        old = self.add_manual(FIRST, FIRST)
        root = self.service.paths["exports"]
        for kind in ("accruals", "buyouts"):
            path, _ = save_snapshot(root, "100", self.client.fetch_report(kind, SECOND))
        result = OzonSyncResult()
        refresh_finance_history(self.service, self.client, "100", path.parent.parent,
                                today=SECOND, months=[(FIRST, SECOND)], unavailable={},
                                notify=lambda _msg: None, result=result)
        self.assertFalse(result.errors)
        runs = self.service.db.list_runs()
        self.assertEqual(runs[0].id, old.run_id)
        self.assertEqual((runs[1].period_start, runs[1].period_end), (str(SECOND), str(SECOND)))
        self.assertEqual(runs[1].units, 0)

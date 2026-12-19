from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from ozon_app.models import Product
from ozon_app.seller_buyout_completion import BACKGROUND_BUYOUTS_SETTING, complete_buyouts
from ozon_app.seller_finance_import import accrual_rows
from ozon_app.seller_reports import SellerReportSnapshot, _ACCRUALS_DAY, _BUYOUTS, _json_report, account_folder, save_snapshot
from ozon_app.seller_prices import (
    PriceSnapshot, PriceSyncResult, SELLER_PRICE, SellerConnectionError, SellerPriceError, SellerRateLimitError,
)
from ozon_app.seller_sync import OzonSyncResult, refresh_finance_history, refresh_financial_reports, refresh_prices_and_orders
from ozon_app.service import AppService, ImportSession
from ozon_app.excel_reader import parse_report
from ozon_app.ui import run_full_display, run_header_display

FIRST = date(2026, 12, 1)
SECOND = FIRST + timedelta(days=1)
MONEY = lambda amount: {"amount": str(amount), "currency": "RUB"}


class SellerStub:
    def __init__(self):
        self.fail_buyouts = set()
        self.inconsistent = set()
        self.price_calls = 0
        self.orders = []
        self.accrual_calls = []
        self.buyout_calls = []
        self.limits = {}

    def sync(self):
        self.price_calls += 1
        return PriceSyncResult((PriceSnapshot(SELLER_PRICE, "2026-12-02T12:00:00Z", {"POT": 20000}),))

    def fetch_report(self, kind, day):
        if kind == "accruals":
            self.accrual_calls.append(day)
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
        return SellerReportSnapshot(kind, last, "Номер отправления;SKU;Артикул;Принят в обработку;Статус;Количество\n".encode(), 0)


class SellerSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base_dir = Path(tmp.name)
        self.service = AppService(self.base_dir)
        self.service.db.save_product(Product("POT", "Горшок", 20, 10))
        self.client = SellerStub()
        self.credentials = SimpleNamespace(client_id="100")
        pause = patch("ozon_app.seller_accrual_period.sleep")
        self.sleep = pause.start()
        self.addCleanup(pause.stop)

    def update(self, today):
        return refresh_financial_reports(self.service, self.credentials, today, lambda _msg: None, client=self.client)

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

    def test_reports_refreshes_finance_only_and_preserves_manual_month(self):
        old = self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        result = self.update(FIRST)
        self.assertFalse(result.errors)
        self.assertEqual(self.client.accrual_calls, [FIRST])
        self.assertEqual(self.client.buyout_calls, [FIRST])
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
        self.assertEqual((self.client.price_calls, self.client.orders), (0, []))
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

    def test_demand_refresh_exposes_prices_before_orders_and_never_touches_finance(self):
        from ozon_app.price_monitor_storage import latest_prices

        seen = []
        def ready(_status):
            rows = latest_prices(self.service.db, self.credentials.client_id)
            seen.append((rows[0]["price_kopecks"], list(self.client.accrual_calls), list(self.client.orders)))

        old = self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        result = refresh_prices_and_orders(self.service, self.credentials, FIRST, lambda _msg: None,
                                          client=self.client, prices_ready=ready)
        self.assertFalse(result.errors)
        self.assertEqual(self.client.accrual_calls + self.client.buyout_calls, [])
        self.assertFalse(result.history)
        self.assertEqual([r.id for r in self.service.db.list_runs()], [old.run_id])
        self.assertEqual({r[0] for r in self.client.orders}, {"orders_fbo", "orders_fbs"})
        self.assertEqual(seen, [(20000, [], [])])

    def test_previous_month_downloads_only_dates_outside_finished_reports(self):
        old = self.add_manual(date(2026, 11, 1), date(2026, 11, 28))
        missing = [date(2026, 11, day) for day in (29, 30)]
        self.assertFalse(self.update(FIRST).errors)
        self.assertEqual(self.client.accrual_calls, [FIRST, *missing])
        self.assertEqual(self.client.buyout_calls, [FIRST, *missing])
        runs = self.service.db.list_runs()
        self.assertEqual(runs[0].id, old.run_id)
        self.assertEqual((runs[1].period_start, runs[1].period_end), ("2026-11-29", "2026-11-30"))
        self.assertFalse(runs[1].incomplete)

        folder = account_folder(self.service.paths["exports"], self.credentials.client_id)
        for day in missing:
            for kind in ("accruals", "buyouts"):
                (folder / day.isoformat() / f"{kind}.json").unlink()
        self.client.accrual_calls.clear()
        self.client.buyout_calls.clear()
        self.assertFalse(self.update(SECOND).errors)
        self.assertEqual(self.client.accrual_calls, [FIRST, SECOND])
        self.assertIn(SECOND, self.client.buyout_calls)
        self.assertTrue(all(day.month == 12 for day in self.client.buyout_calls))
        self.assertEqual([item.id for item in self.service.db.list_runs()[:2]], [old.run_id, runs[1].id])

    def test_failed_buyout_and_inconsistent_total_do_not_replace_a_previous_run(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        self.assertFalse(self.update(FIRST).errors)
        old_id = self.service.db.list_runs()[-1].id
        self.client.fail_buyouts.add(SECOND)
        self.assertTrue(self.update(SECOND).errors)
        prior, draft = self.service.db.list_runs()[-2:]
        self.assertEqual(prior.id, old_id)
        self.assertFalse(prior.incomplete)
        self.assertTrue(draft.incomplete)
        self.assertEqual((draft.period_start, draft.period_end), (str(SECOND), str(SECOND)))
        self.client.fail_buyouts.clear()
        self.client.inconsistent.add(FIRST)
        self.assertTrue(any("не совпала" in text for text in self.update(SECOND).errors))
        self.assertEqual([run.id for run in self.service.db.list_runs()[-2:]], [old_id, draft.id])

    def test_saved_buyouts_including_empty_days_are_reused_after_successful_sync(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        third = SECOND + timedelta(days=1)
        fourth = third + timedelta(days=1)
        with patch("ozon_app.seller_reports.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
            self.assertFalse(self.update(third).errors)
            self.assertEqual(self.client.buyout_calls, [FIRST, SECOND, third])
            folder = account_folder(self.service.paths["exports"], self.credentials.client_id)
            self.assertFalse((folder / "pending_buyout_days.json").exists())
            no_buyouts = folder / str(SECOND) / "buyouts.json"
            self.assertEqual(json.loads(no_buyouts.read_bytes())["response"]["products"], [])

            # A freshly opened app reads the saved results even with no pending list.
            self.service = AppService(self.base_dir)
            self.client.buyout_calls.clear()
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
            result = self.update(fourth)

        self.assertFalse(result.errors)
        self.assertEqual(self.client.buyout_calls, [third, fourth])
        self.assertIn("Выкупы маркетплейсом: использовано ранее скачанных дней 2.", result.progress)
        self.assertFalse(self.service.db.list_runs()[-1].incomplete)

    def test_paused_buyout_retries_missed_day_and_creates_the_december_run(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        self.client.limits[SECOND] = ["50"]
        first = refresh_financial_reports(self.service, self.credentials, SECOND, lambda _msg: None,
                             client=self.client, cancelled=lambda: self.sleep.called and self.sleep.call_count > 4)
        self.assertTrue(first.cancelled)
        self.assertEqual(self.client.buyout_calls, [FIRST, SECOND])
        old_runs = self.service.db.list_runs()
        self.assertEqual(len(old_runs), 2)
        self.assertTrue(old_runs[-1].incomplete)
        self.assertEqual(self.service.db.load_calculation(old_runs[-1].id).pending_buyout_days, (FIRST, SECOND))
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
            second = refresh_financial_reports(self.service, self.credentials, SECOND, messages.append, client=self.client)
        self.assertFalse(second.errors)
        self.assertTrue(any("02.12.2026" in m and "через 50 сек" in m for m in messages))
        self.assertEqual(second_day_ticks, [0, 200])
        self.assertEqual(self.client.buyout_calls[:2], [SECOND, SECOND])
        self.assertNotIn(FIRST, self.client.buyout_calls)
        self.assertEqual(self.service.db.list_runs()[-1].period_end, str(SECOND))
        self.assertFalse(self.service.db.list_runs()[-1].incomplete)
        self.assertEqual(second.completed_buyouts, 1)

    def test_buyout_retry_survives_more_than_the_old_four_attempts(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        self.client.limits[FIRST] = ["1", "1", "1", "1"]
        result = self.update(FIRST)
        self.assertFalse(result.errors)
        self.assertEqual(self.client.buyout_calls, [FIRST] * 5)
        detail = next(m for m in result.progress if m.startswith("Выкупы маркетплейсом: обновлено дней"))
        self.assertIn("ожиданий из-за лимита Ozon: 4", detail)
        self.assertIn("максимальная пауза 16 сек", detail)
        self.assertFalse(self.service.db.list_runs()[-1].incomplete)

    def test_learned_buyout_cooldown_is_used_before_next_days(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        fourth = date(2026, 12, 4)
        self.client.limits[FIRST] = ["5"]
        messages = []
        result = refresh_financial_reports(self.service, self.credentials, fourth, messages.append,
                                            client=self.client)
        self.assertFalse(result.errors)
        # Первый день: 429 и повтор через 5 с. Затем после успешного ответа
        # приложение само ждёт выученные 5 с перед каждым следующим днём,
        # поэтому дополнительных 429 нет.
        self.assertEqual(self.client.buyout_calls,
                         [FIRST, FIRST, SECOND, date(2026, 12, 3), fourth])
        self.assertEqual(self.sleep.call_count, 80)
        self.assertTrue(any(SECOND.strftime("%d.%m.%Y") in m and "через 5 сек" in m for m in messages))
        detail = next(m for m in result.progress if m.startswith("Выкупы маркетплейсом: обновлено дней"))
        self.assertIn("обновлено дней 4", detail)
        self.assertIn("подтверждено пустых ответов (выкупов нет): 3", detail)
        self.assertIn("ожиданий из-за лимита Ozon: 1", detail)
        self.assertEqual(self.service.db.list_runs()[-1].period_end, str(fourth))
        self.assertFalse(self.service.db.list_runs()[-1].incomplete)

    def test_disabled_background_and_manual_buyouts_replace_one_draft(self):
        old = self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        third = SECOND + timedelta(days=1)
        self.service.db.set_setting(BACKGROUND_BUYOUTS_SETTING, "0")
        result = self.update(third)
        self.assertFalse(result.errors)
        self.assertEqual(self.client.buyout_calls, [])
        draft = self.service.db.list_runs()[-1]
        self.assertEqual(result.incomplete, {draft.id: (FIRST, SECOND, third)})
        self.assertEqual(draft.units, 2)
        self.assertIn("Неполный", run_header_display(2, draft))
        self.assertIn("Неполный", run_full_display(2, draft))

        report = self.service.paths["exports"] / "Выкупы.xlsx"
        book = Workbook()
        book.active.append(["Отчёт за период с 01.12.2026 по 02.12.2026"])
        book.active.append(["Код товара продавца", "Код товара OZON", "Товар", "Номер отправления",
                            "Цена реализации с НДС, руб.", "Кол-во", "Итого к начислению, руб.", "Дата"])
        book.active.append(["POT", 123, "Горшок", "111-0001-1", 60, 1, 60, FIRST])
        book.active.append(["POT", 123, "Горшок", "111-0003-1", 75, 1, 75, SECOND])
        book.save(report)
        book.close()
        remaining_id = complete_buyouts(self.service, draft.id, [report])
        remaining = self.service.db.load_calculation(remaining_id)
        self.assertEqual(remaining.pending_buyout_days, (third,))
        self.assertEqual(remaining.already_accrued_realization_rows, 1)
        self.assertEqual(remaining.realization_revenue, 75)
        self.assertEqual(remaining.totals()["units"], 3)

        final_id = complete_buyouts(self.service, remaining_id)
        runs = self.service.db.list_runs()
        self.assertEqual([run.id for run in runs], [old.run_id, final_id])
        self.assertFalse(runs[-1].incomplete)
        self.assertEqual(self.service.db.load_calculation(final_id).realization_revenue, 75)
        self.assertTrue(any("не было: 03.12.2026" in e["message"]
                            for e in self.service.db.list_quality_events(final_id)))

        self.service.db.set_setting(BACKGROUND_BUYOUTS_SETTING, "1")
        self.assertFalse(self.update(third + timedelta(days=1)).errors)
        self.assertFalse(set(self.client.buyout_calls).intersection({FIRST, SECOND, third}))
        self.assertEqual(self.service.db.load_calculation(self.service.db.list_runs()[-1].id).realization_revenue, 75)

    def test_connection_error_in_prices_does_not_stop_refresh(self):
        self.add_manual(date(2026, 11, 1), date(2026, 11, 30))
        recovered = self.client.sync()
        with patch.object(self.client, "sync", side_effect=[SellerConnectionError("timeout"), recovered]) as sync:
            result = refresh_prices_and_orders(self.service, self.credentials, FIRST, lambda _: None, client=self.client)
        self.assertFalse(result.errors)
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(self.service.db.list_runs()[-1].period_end, "2026-11-30")
        self.client.orders.clear()
        with patch.object(self.client, "sync", side_effect=SellerPriceError("Цены недоступны")):
            failed = refresh_prices_and_orders(self.service, self.credentials, FIRST, lambda _: None, client=self.client)
        self.assertTrue(failed.errors)
        self.assertEqual({r[0] for r in self.client.orders}, {"orders_fbo", "orders_fbs"})
        self.assertEqual(self.client.accrual_calls + self.client.buyout_calls, [])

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

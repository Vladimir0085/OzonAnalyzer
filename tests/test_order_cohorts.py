import csv
import io
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from ozon_app.calculator import calculate_run
from ozon_app.excel_reader import parse_report
from ozon_app.models import AccrualRow, Product, RealizationRow
from ozon_app.order_analysis import analyze_orders, group_orders
from ozon_app.order_files import parse_orders
from ozon_app.order_sync import SCHEMES, _save_range, import_orders, order_plan, seed_legacy, sync_orders
from ozon_app.price_monitor_storage import save_snapshots
from ozon_app.seller_finance_import import encode_finance_source
from ozon_app.seller_prices import PriceSnapshot, SellerPriceError
from ozon_app.seller_reports import account_folder
from ozon_app.seller_sync import OzonSyncResult
from ozon_app.service import AppService

D = date.fromisoformat
TODAY = D("2026-12-05")
PREVIOUS = D("2026-11-01")
FBO, FBS = SCHEMES


def row(posting, day, status="Доставлен", sku="1000", qty=1, delivered=""):
    return [posting, sku, "POT", day + " 12:00", status, qty, delivered, "140,10", "RUB", "ABC", "ord-" + posting]


def contents(*rows, scheme=FBS):
    out = io.StringIO(newline="")
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Номер отправления", "SKU", "Артикул", "Принят в обработку", "Статус", "Количество",
                     "Дата доставки", "Оплачено покупателем", "Код валюты покупателя",
                     "Код этикетки" if scheme == FBS else "Объект размещения", "Номер заказа"])
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")


class CohortTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = AppService(self.root)
        self.db = self.service.db
        self.account = "101"
        self.folder = account_folder(self.service.paths["exports"], self.account)

    def csv(self, client, *rows, scheme=FBS):
        path = self.root / "manual.csv"
        path.write_bytes(contents(*rows, scheme=scheme))
        return import_orders(self.db, client, None, [path])

    def test_legacy_coverage_empty_days_open_orders_and_restart(self):
        path = self.folder / "orders-by-month/2026-11/orders_fbs.csv"
        path.parent.mkdir(parents=True)
        path.write_bytes(contents(row("done", "2026-11-01", delivered="2026-12-01 10:00"),
                                  row("open", "2026-11-29", "Доставляется")))
        self.assertFalse(seed_legacy(self.db, self.folder, self.account, FBS, TODAY))
        spans = order_plan(self.db, self.account, FBS, TODAY, PREVIOUS)
        self.assertEqual(spans, [(D("2026-12-01"), TODAY), (D("2026-11-29"), D("2026-11-29"))])
        for first, last in spans:
            data = contents() if first.month == 12 else contents(row("open", "2026-11-29", delivered="2026-12-05 11:00"))
            _save_range(self.db, self.folder, self.account, FBS, first, last, TODAY, data, lambda: False)
        self.assertEqual(len(parse_orders(path.read_bytes()).lines), 2)
        reopened = AppService(self.root).db
        self.assertEqual(order_plan(reopened, self.account, FBS, TODAY, PREVIOUS), [(TODAY, TODAY)])
        self.assertEqual(order_plan(reopened, self.account, FBS, TODAY+timedelta(days=1), PREVIOUS),
                         [(TODAY, TODAY+timedelta(days=1))])
        self.assertIn((PREVIOUS, D("2026-11-30")), order_plan(reopened, self.account, FBO, TODAY, PREVIOUS))
        self.assertIn((PREVIOUS, D("2026-11-30")), order_plan(reopened, "202", FBS, TODAY, PREVIOUS))

    def test_open_historical_day_is_refreshed_once_per_day_not_once_per_click(self):
        nov = D("2026-11-23")
        archive = self.folder / str(nov) / "orders_fbs.csv"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(contents(row("open", str(nov), "Доставляется")))
        seed_legacy(self.db, self.folder, self.account, FBS, TODAY)
        _save_range(self.db, self.folder, self.account, FBS, nov, nov, TODAY, archive.read_bytes(), lambda: False)
        def covers(d, spans):
            return any(a <= d <= b for a, b in spans)
        self.assertFalse(covers(nov, order_plan(self.db, self.account, FBS, TODAY, PREVIOUS)))
        self.assertTrue(covers(nov, order_plan(self.db, self.account, FBS, TODAY+timedelta(days=1), PREVIOUS)))

    def test_failed_partial_or_cancelled_report_does_not_erase_rows_or_mark_days(self):
        day = D("2026-12-01")
        data = contents(row("post", str(day), "Доставляется"), row("post", str(day), sku="2000"))
        _save_range(self.db, self.folder, self.account, FBS, day, day, day, data, lambda: False)
        file = self.folder / "orders-by-month/2026-12/orders_fbs.csv"
        for reply, cancelled in [(contents(row("post", str(day))), False), (b"pending", False), (data, True)]:
            with self.assertRaises(SellerPriceError):
                _save_range(self.db, self.folder, self.account, FBS, day, day, TODAY, reply, lambda: cancelled)
            self.assertEqual(file.read_bytes(), data)
        self.assertIn("Доставляется", {o.status for o in parse_orders(file.read_bytes()).lines})
        with self.db.read() as con:
            self.assertEqual([r[0] for r in con.execute("SELECT checked_on FROM ozon_order_days")], [str(day)])

    def test_api_failure_for_one_scheme_is_retried_without_erasing_other_coverage(self):
        class API:
            def __init__(self):
                self.calls = []

            def fetch_orders_period(self, scheme, first, last):
                self.calls.append((scheme, first, last))
                if scheme == FBO and first == PREVIOUS:
                    raise SellerPriceError("Нет связи")
                return SimpleNamespace(contents=contents(scheme=scheme))

        api = API()
        for _ in range(2):
            result = OzonSyncResult()
            api.calls.clear()
            sync_orders(self.db, self.folder, self.account, api, TODAY, lambda _: None, result, lambda: False)
            self.assertTrue(result.errors)
        self.assertIn((FBO, PREVIOUS, D("2026-11-30")), api.calls)
        self.assertNotIn((FBS, PREVIOUS, D("2026-11-30")), api.calls)
        # Returning after a hiatus: every never-queried day since tracking started is planned.
        self.assertIn((D("2027-01-01"), D("2027-01-31")),
                      order_plan(self.db, self.account, FBS, D("2027-03-02"), D("2027-02-01")))

    def test_old_manual_csv_does_not_reset_status_or_trigger_unrelated_months(self):
        current = row("p", "2026-10-30", "Доставляется")
        self.assertEqual(self.csv(self.account, current), 1)
        self.assertEqual(self.csv(self.account, current), 0)
        plan = order_plan(self.db, self.account, FBS, TODAY, PREVIOUS)
        self.assertIn((D("2026-10-30"), D("2026-10-30")), plan)
        _save_range(self.db, self.folder, self.account, FBS, D("2026-10-30"), D("2026-10-30"), TODAY,
                    contents(row("p", "2026-10-30")), lambda: False)
        self.csv(self.account, current)
        plan = order_plan(self.db, self.account, FBS, TODAY, PREVIOUS)
        self.assertTrue(all(first >= PREVIOUS for first, _ in plan))
        with self.assertRaises(SellerPriceError):
            parse_orders(contents(current), FBO)
        with self.assertRaises(SellerPriceError):
            parse_orders(contents(current, current))

    def sale(self, post, kind, amount, qty=0, price=0, day=TODAY, sku="1000"):
        return AccrualRow("s", "s", 1, post, day, kind, "POT", sku, "Горшок", qty, price, amount,
                          "Продажи" if kind == "Сумма реализации" else "", True)

    def archive(self, rows, buys=(), day=TODAY, *, end=None, pending=(), cost=30, client=None):
        sources = []
        for kind, lines in (("accruals", rows), ("buyouts", buys)):
            p = self.root / (kind + ".json")
            p.write_bytes(encode_finance_source(client or self.account, kind, day, end or day, lines,
                                                pending=pending if kind == "buyouts" else ()))
            sources.append(parse_report(p))
        calc = calculate_run(sources, {"POT": Product("POT", "Горшок", cost, 0)}, .06)
        return self.db.save_api_run(calc, self.service._store_source_files(sources), client or self.account)[0]

    def test_order_date_finance_lag_returns_late_fees_exact_sku_and_distinct_prices(self):
        self.csv(self.account, row("sale", "2026-10-30", qty=2), row("sale", "2026-10-30", sku="2000"),
                 row("new", "2026-12-05", "Доставляется"))
        self.csv(self.account, row("other", "2026-11-30"), scheme=FBO)
        self.csv("202", row("sale", "2026-09-15", qty=2))
        save_snapshots(self.db, self.account, (
            PriceSnapshot("site", "2026-10-29T01:00:00+00:00", {"POT": 12000}),
            PriceSnapshot("seller", "2026-12-04T01:00:00+00:00", {"POT": 18000})))
        sale = self.sale("sale", "Сумма реализации", 260, 2, 150)
        buy = RealizationRow("s", "s", 2, "POT", "1000", "", "sale", 130, 2, 260, TODAY)
        rid = self.archive([sale, self.sale("sale", "Логистика", -40)], [buy])
        later = TODAY + timedelta(days=10)
        self.archive([self.sale("sale", "Возврат суммы реализации", -130, 1, day=later),
                      self.sale("sale", "Обратная логистика", -5, day=later)], day=later)
        before = self.db.load_calculation(rid).totals()
        items, warnings = analyze_orders(self.service, self.account)
        self.assertFalse(warnings)
        self.assertEqual(len(items), 4)
        x = next(i for i in items if i.order.key == ("sale", "1000"))
        self.assertEqual((x.order.accepted[:10], x.order.qty, x.returned, x.seller, x.site, x.order.paid),
                         ("2026-10-30", 2, 1, 15000, 12000, 14010))
        self.assertEqual(x.operation_days, {TODAY, later})
        self.assertEqual((x.cash, x.direct), (85, 47.2))   # 85 - 30 - 7.80
        new = next(i for i in items if i.order.posting == "new")
        self.assertEqual((new.seller, new.cash, new.direct), (18000, None, None))
        unresolved = next(i for i in items if i.order.sku == "2000")
        self.assertIsNone(unresolved.seller)  # Later observation cannot price an older order.
        self.assertIsNone(unresolved.cash)
        self.assertEqual(self.db.load_calculation(rid).totals(), before)
        self.assertIsNone(analyze_orders(self.service, "202")[0][0].cash)
        self.assertEqual(next(group_orders([x]))[-2:], (2, 47.2))
        self.assertIsNone(next(group_orders([new]))[-1])

    def test_missing_cost_incomplete_data_and_cancelled_orders_are_not_zero_profit(self):
        self.csv(self.account, row("draft", "2026-12-01", qty=2), row("cancel", "2026-12-01", "Отменён"),
                 row("no-cost", "2026-12-01"))
        self.archive([self.sale("draft", "Сумма реализации", 150, 1, 150)], pending=[str(TODAY)])
        day = TODAY + timedelta(days=1)
        self.archive([self.sale("cancel", "Логистика", -33, day=day)], day=day)
        day += timedelta(days=1)
        self.archive([self.sale("no-cost", "Сумма реализации", 150, 1, 150, day=day)], day=day, cost=0)
        items, _ = analyze_orders(self.service, self.account)
        by_name = {i.order.posting: i for i in items}
        self.assertIsNone(by_name["draft"].direct)
        self.assertIn("Неполный", by_name["draft"].reason)
        self.assertEqual((by_name["cancel"].cash, by_name["cancel"].direct), (-33, -33))
        self.assertIsNone(by_name["no-cost"].direct)
        self.assertIn("себестоимости", by_name["no-cost"].reason)

    def test_order_csv_ambiguous_time_does_not_receive_future_price(self):
        self.csv(self.account, row("one", "2026-12-01"))
        for instant, price in (("2026-12-01T06:00:00+00:00", 19000), ("2026-12-01T10:00:00+00:00", 20000)):
            save_snapshots(self.db, self.account, (PriceSnapshot("seller", instant, {"POT": price}),))
        self.assertIsNone(analyze_orders(self.service, self.account)[0][0].seller)

"""Regression coverage for report-period prices vs order/accounting prices."""
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from ozon_app.analysis_price_history import AnalysisPrices
from ozon_app.database import Database
from ozon_app.models import Product, ProductResult, RunCalculation
from ozon_app.price_analysis import build_price_analysis_points, with_price_checks
from ozon_app.price_analysis_export import export_price_analysis
from ozon_app.price_monitor_storage import save_snapshots
from ozon_app.seller_prices import PriceSnapshot


class MonitoredPriceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.db = Database(self.folder / "stores.sqlite")
        self.account = "101"

    def financial(self, start, end, *products):
        result = RunCalculation(None, date.fromisoformat(start), date.fromisoformat(end), .06,
                                list(products), 0, {}, {})
        return self.db.save_run(result, {})

    def check(self, day, hour, kind, prices, client=None):
        at = datetime(2026, 12, day, hour).astimezone().astimezone(timezone.utc).isoformat()
        save_snapshots(self.db, client or self.account, (PriceSnapshot(kind, at, prices),))

    def periods(self, articles=("A",)):
        history = AnalysisPrices.read(self.db, self.account)
        history.today = date(2026, 12, 5)
        return history, build_price_analysis_points(self.db.list_runs(), set(articles), self.db.load_calculation, history)

    def test_new_price_at_the_check_time_and_monthly_finances_once(self):
        product = ProductResult("A", "Товар", 20, 5, units=3, revenue_no_points=360, financial_result=255,
                                tax_override=15, automatic_ceiling_price=135)
        old = self.financial("2026-11-01", "2026-11-30", product)
        self.db.save_manual_ceiling_price(old, "A", 142)
        current = self.financial("2026-12-01", "2026-12-05", product)
        self.db.save_manual_ceiling_price(current, "A", 136)
        self.check(5, 9, "seller", {"a": 16000})
        self.check(5, 10, "site", {"a": 15100})
        self.check(5, 12, "seller", {"a": 16500})
        self.check(6, 8, "seller", {"a": 18000})       # cannot leak into 1–5 Dec
        history, reports = self.periods()
        self.assertEqual([p.ceiling_price for p in reports], [142, 165])
        latest = reports[-1]
        self.assertEqual((latest.site_price, latest.seller_checked, latest.site_checked, latest.source),
                         (151, "05.12.2026 12:00:00", "05.12.2026 10:00:00", "Ozon"))
        self.assertEqual((latest.units, latest.price, latest.net_profit), (3, 120, 165))
        self.assertFalse(latest.comparable)
        self.assertEqual(self.db.load_calculation(current).products[0].ceiling_price, 136)
        table, chart = with_price_checks(reports, history, "A")
        self.assertEqual([(p.run_id, p.ceiling_price) for p in table], [(old, 142), (current, 165), (None, 180)])
        self.assertEqual([(p.at.hour, p.ceiling_price) for p in chart
                          if p.run_id is None and p.seller_marker and p.at.day == 5], [(9, 160), (12, 165)])
        self.assertFalse(next(p for p in chart if p.run_id == current).seller_marker)
        self.assertTrue(all(p.units is None and p.net_profit is None for p in chart if p.run_id is None))
        path = export_price_analysis(self.folder / "example.xlsx", self.db.list_runs(), {"A": "Товар"},
                                     self.db.load_calculation, {old: 10, current: 11}, history)
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            rows = list(book.active.values)[1:]
            self.assertEqual([(r[2], r[5], r[6], r[9]) for r in rows],
                             [(10, 142, 3, None), (11, 165, 3, 151), (None, 180, None, 151)])
            self.assertEqual(rows[1][11], latest.seller_checked)
            self.assertIsNone(rows[-1][7])
        finally:
            book.close()

    def test_preserve_last_actual_confirmation_on_historical_cutoff(self):
        self.check(1, 8, "seller", {"A": 16000})
        self.check(4, 13, "seller", {"A": 16000})
        self.check(5, 9, "site", {"A": 15000})
        self.check(8, 9, "seller", {"A": 16000})
        self.db = Database(self.db.path)
        self.financial("2026-12-05", "2026-12-06", ProductResult("A", "Товар", 10, 2))
        history, reports = self.periods()
        point = reports[0]
        self.assertEqual((point.units, point.net_profit, point.ceiling_price, point.seller_checked, point.site_price),
                         (0, 0, 160, "04.12.2026 13:00:00", 150))
        self.assertTrue(point.comparable)
        table, _ = with_price_checks(reports, history, "A", {2025})
        self.assertFalse(any(p.run_id is None for p in table))
        with self.db.read() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM ozon_price_observations WHERE kind='seller'").fetchone()[0], 1)

    def test_missing_sales_missing_seller_and_unrelated_account_or_sku(self):
        self.check(2, 8, "seller", {"B": 25000, "ARCH": 10000}, client="202")
        self.check(5, 8, "site", {"A": 15100})
        self.check(5, 12, "seller", {"B": 26000, "ARCH": 9000})
        self.db.save_product(Product("ARCH", "Архив", active=False))
        old = self.financial("2026-12-01", "2026-12-03", ProductResult("A", "Товар", 2, 2))
        self.db.save_manual_ceiling_price(old, "A", 129)
        self.financial("2026-12-04", "2026-12-05",
                       ProductResult("A", "Товар", 20, 0, units=1, automatic_ceiling_price=135))
        history, reports = self.periods()
        self.assertEqual((reports[0].ceiling_price, reports[0].source), (129, "Вручную"))
        self.assertIsNone(reports[1].ceiling_price)
        self.assertEqual((reports[1].source, reports[1].site_price), ("Нет проверки цены продавца", 151))
        self.assertIn("B", history.products(self.db))
        self.assertNotIn("ARCH", history.products(self.db))
        # B has never sold in either report. Only its observed price is available.
        _, only_price = self.periods(("B",))
        self.assertEqual(len(only_price), 1)
        self.assertEqual((only_price[0].ceiling_price, only_price[0].units, only_price[0].net_profit), (260, None, None))
        standalone, _ = with_price_checks([], history, "B")
        self.assertEqual([(p.ceiling_price,p.units) for p in standalone], [(260,None)])

    def test_bound_account_and_weighted_group_do_not_leak_prices(self):
        self.check(2, 8, "seller", {"A": 25000}, client="202")
        self.check(2, 8, "seller", {"A": 20500, "B": 30500})
        p = ProductResult("A", "", 1, 1, units=3)
        q = ProductResult("B", "", 1, 1, units=1)
        run = self.financial("2026-12-03", "2026-12-05", p, q)
        from unittest.mock import patch
        with patch.object(self.db, "api_accounts_by_run", return_value={run:"202"}):
            _, reports = self.periods()
            self.assertEqual(reports[0].ceiling_price, 250)
        with patch.object(self.db, "api_accounts_by_run", return_value={run:"101"}):
            _, group = self.periods(("A","B"))
            self.assertEqual((group[0].ceiling_price, group[0].units, group[0].comparable), (230, 4, True))

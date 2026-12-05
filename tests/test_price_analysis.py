from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from ozon_app.database import Database
from ozon_app.models import Product, ProductResult, RunCalculation
from ozon_app.price_analysis import axis_bounds, build_price_analysis_points
from ozon_app.price_analysis_export import export_price_analysis


class PriceAnalysisTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "test.sqlite3")

    def save_report(self, day, products):
        calculation = RunCalculation(
            run_id=None, period_start=day, period_end=day, tax_rate=0.06,
            products=products, unallocated_total=-500, unallocated={}, accrual_stats={},
        )
        return self.db.save_run(calculation, {})

    def test_selected_articles_use_weighted_price_and_historical_cost_and_tax(self):
        newer = self.save_report(date(2026, 2, 1), [
            ProductResult("A", "Горшок", 30, 10, units=9, revenue_no_points=810,
                          points=90, financial_result=730, tax_override=36),
            ProductResult("B", "Набор", 60, 20, units=1, revenue_no_points=280,
                          partner_programs=20, financial_result=200, tax_override=15),
            ProductResult("C", "Другой товар", 1, 1, units=200, revenue_no_points=5000),
        ])
        older = self.save_report(date(2025, 12, 1), [
            ProductResult("A", "Горшок", 20, 5, units=2, revenue_no_points=180,
                          financial_result=120, tax_override=9),
        ])
        runs = list(reversed(self.db.list_runs()))
        points = build_price_analysis_points(runs, {"A", "B"}, self.db.load_calculation)
        self.assertEqual([p.run_id for p in points], [older, newer])
        self.assertEqual(points[0].period, "01.12.2025")
        self.assertEqual(points[0].net_profit, 61)
        self.assertEqual(points[1].units, 10)
        self.assertEqual(points[1].price, 120)
        self.assertEqual(points[1].net_profit, 439)
        self.assertAlmostEqual(points[1].profitability, 439 / 440)
        self.assertEqual(self.db.historical_products(), {"A": "Горшок", "B": "Набор", "C": "Другой товар"})

    def test_return_only_and_missing_cost_do_not_acquire_price_or_profitability(self):
        self.save_report(date(2026, 1, 1), [
            ProductResult("A", "Горшок", 25, 0, units=-1, revenue_no_points=-100,
                          financial_result=-80, tax_override=-6),
        ])
        self.save_report(date(2026, 2, 1), [
            ProductResult("A", "Горшок", 0, 0, units=1, revenue_no_points=100,
                          financial_result=80, tax_override=6),
        ])
        self.save_report(date(2026, 3, 1), [ProductResult("B", "Набор", 35, 0)])
        points = build_price_analysis_points(self.db.list_runs(), {"A"}, self.db.load_calculation)
        self.assertEqual(len(points), 2)
        self.assertIsNone(points[0].price)
        self.assertIsNone(points[0].profitability)
        self.assertEqual(points[0].net_profit, -49)
        self.assertEqual(points[1].price, 100)
        self.assertIsNone(points[1].profitability)

    def test_product_list_can_exclude_archived_catalog_articles(self):
        self.save_report(date(2026, 2, 1), [
            ProductResult("A", "Активный", 30, 10),
            ProductResult("B", "Архивный", 30, 10),
            ProductResult("C", "Товар из отчета", 30, 10),
        ])
        self.db.save_product(Product("A", "Активный"))
        self.db.save_product(Product("B", "Архивный", active=False))
        self.assertEqual(self.db.historical_products(exclude_archived=True), {"A": "Активный", "C": "Товар из отчета"})

    def test_price_export_has_one_filterable_sheet_with_individual_product_values(self):
        old = self.save_report(date(2025, 12, 1), [
            ProductResult("A", "Горшок", 30, 10, units=2, revenue_no_points=180),
        ])
        newer = self.save_report(date(2026, 2, 1), [
            ProductResult(
                "A", "Горшок", 30, 10, units=9, revenue_no_points=900, financial_result=730,
                tax_override=36, automatic_ceiling_price=110,
            ),
            ProductResult("B", "Набор", 60, 20, units=1, revenue_no_points=300, financial_result=200),
        ])
        self.db.save_manual_ceiling_price(newer, "A", 115)
        runs = [run for run in self.db.list_runs() if run.id != old]
        loaded = []

        def load(run_id):
            loaded.append(run_id)
            return self.db.load_calculation(run_id)

        with TemporaryDirectory() as directory:
            path = export_price_analysis(
                Path(directory) / "Анализ цен.xlsx", runs,
                {"B": "Набор", "A": "Горшок", "C": "=Товар"}, load, {newer: 2},
            )
            workbook = load_workbook(path, data_only=True)
            try:
                self.assertEqual(workbook.sheetnames, ["Анализ цен"])
                sheet = workbook.active
                self.assertEqual(sheet.auto_filter.ref, "A1:M4")
                self.assertEqual(sheet.freeze_panes, "C2")
                rows = list(sheet.values)
                self.assertEqual(rows[1][:8], ("A", "Горшок", 2, "01.02.2026", 100, 115, 9, 334))
                self.assertAlmostEqual(rows[1][8], 334 / 360)
                self.assertEqual(rows[2][0:7], ("B", "Набор", 2, "01.02.2026", 300, None, 1))
                self.assertEqual(rows[3][:4], ("C", "=Товар", None, "Нет данных за выбранный период"))
            finally:
                workbook.close()
        self.assertEqual(loaded, [newer])

    def test_chart_ranges_handle_constant_values_returns_and_zero(self):
        self.assertEqual(axis_bounds([]), (0, 1))
        self.assertEqual(axis_bounds([200, 200]), (190, 210))
        self.assertEqual(axis_bounds([0], include_zero=True), (0, 1))
        self.assertLess(axis_bounds([-5, 7], include_zero=True)[0], -5)

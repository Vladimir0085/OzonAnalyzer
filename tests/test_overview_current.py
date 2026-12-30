from __future__ import annotations

import unittest

from ozon_app.calculator import calculate_scenario
from ozon_app.models import ProductResult
from ozon_app.overview_column_settings import normalize_column_preferences
from ozon_app.overview_current import current_overview_metrics, planned_overview_metrics
from ozon_app.ui import OVERVIEW_COLUMN_SPECS, _result_values


class OverviewCurrentMetricsTests(unittest.TestCase):
    def setUp(self):
        self.result = ProductResult(
            "A", "Товар", material_cost=50, labor_cost=0, units=10,
            revenue_no_points=12000, commission=-1200, financial_result=9700,
            automatic_ceiling_price=1500,
        )

    def test_scales_period_average_to_current_api_ceiling(self):
        metrics = current_overview_metrics(self.result, 0.06, 1800)
        self.assertEqual(metrics.ceiling_price, 1800)
        self.assertAlmostEqual(metrics.average_price, 1440)
        expected = calculate_scenario(self.result, 0.06, 1440).profitability
        self.assertAlmostEqual(metrics.profitability, expected)
        self.assertNotAlmostEqual(metrics.profitability, self.result.profitability(0.06))

    def test_current_average_does_not_change_the_historical_report_price(self):
        before = self.result.average_price()
        current_overview_metrics(self.result, 0.06, 1800)
        self.assertEqual(self.result.average_price(), before)
        self.assertEqual(self.result.ceiling_price, 1500)

    def test_planned_price_scales_average_sale_by_period_discount_ratio(self):
        lower = planned_overview_metrics(self.result, 0.06, 1200)
        higher = planned_overview_metrics(self.result, 0.06, 1800)
        self.assertAlmostEqual(lower.average_price, 1200 * 1200 / 1500)
        self.assertAlmostEqual(higher.average_price, 1800 * 1200 / 1500)
        self.assertAlmostEqual(higher.average_price, 1440)
        self.assertAlmostEqual(lower.profitability,
                               calculate_scenario(self.result, 0.06, 960).profitability)
        self.assertAlmostEqual(higher.profitability,
                               calculate_scenario(self.result, 0.06, 1440).profitability)
        self.assertGreater(higher.profitability, lower.profitability)
        self.assertIsNone(planned_overview_metrics(self.result, 0.06, None).average_price)
        no_sales = ProductResult("B", "Без продаж", 50, 0, units=0, automatic_ceiling_price=1500)
        self.assertIsNone(planned_overview_metrics(no_sales, 0.06, 1800).profitability)

    def test_missing_or_invalid_inputs_give_empty_estimate(self):
        self.assertEqual(current_overview_metrics(self.result, 0.06, None).average_price, None)
        self.assertEqual(current_overview_metrics(self.result, 0.06, 0).ceiling_price, None)
        no_sales = ProductResult("B", "Без продаж", 50, 0, units=0, automatic_ceiling_price=1500)
        metrics = current_overview_metrics(no_sales, 0.06, 1800)
        self.assertEqual(metrics.ceiling_price, 1800)
        self.assertIsNone(metrics.average_price)
        self.assertIsNone(metrics.profitability)
        no_period_ceiling = ProductResult("C", "Без предельной", 50, 0, units=1,
                                          revenue_no_points=1000, financial_result=700)
        metrics = current_overview_metrics(no_period_ceiling, 0.06, 1200)
        self.assertEqual(metrics.ceiling_price, 1200)
        self.assertIsNone(metrics.average_price)
        self.assertIsNone(metrics.profitability)

    def test_columns_are_inserted_after_period_ceiling_for_new_and_saved_layouts(self):
        ids = [column_id for column_id, _heading, _width in OVERVIEW_COLUMN_SPECS]
        position = ids.index("ceiling_price")
        self.assertEqual(ids[position + 1:position + 4],
                         ["current_ceiling_price", "current_average_price", "current_profitability"])
        headings = {column_id: heading for column_id, heading, _width in OVERVIEW_COLUMN_SPECS}
        self.assertEqual(headings["current_ceiling_price"], "Текущая предельная цена")
        self.assertEqual(headings["current_average_price"], "Текущая средняя цена")
        self.assertEqual(headings["current_profitability"], "Текущая доходность")
        old_saved = [{"id": column_id, "visible": True} for column_id in ids
                     if column_id not in ("current_ceiling_price", "current_average_price", "current_profitability")]
        normalized = normalize_column_preferences(old_saved)
        migrated = [item.column_id for item in normalized]
        cpos = migrated.index("ceiling_price")
        self.assertEqual(migrated[cpos + 1:cpos + 4],
                         ["current_ceiling_price", "current_average_price", "current_profitability"])

    def test_overview_row_shows_current_values_in_their_columns(self):
        values = _result_values(self.result, 0.06, current_ceiling_prices={"A": 1800})
        columns = [column_id for column_id, _heading, _width in OVERVIEW_COLUMN_SPECS]
        row = dict(zip(columns, values))
        self.assertEqual(row["avg_price"], "1 200.00 ₽")
        self.assertEqual(row["ceiling_price"], "1 500.00 ₽")
        self.assertEqual(row["current_ceiling_price"], "1 800.00 ₽")
        self.assertEqual(row["current_average_price"], "1 440.00 ₽")
        expected = calculate_scenario(self.result, 0.06, 1440).profitability
        self.assertEqual(row["current_profitability"], f"{expected * 100:,.2f}%".replace(",", " "))
        by_column = dict(zip(columns, _result_values(self.result, 0.06)))
        self.assertEqual(by_column["current_ceiling_price"], "—")
        self.assertEqual(by_column["current_average_price"], "—")
        self.assertEqual(by_column["current_profitability"], "—")


if __name__ == "__main__":
    unittest.main()

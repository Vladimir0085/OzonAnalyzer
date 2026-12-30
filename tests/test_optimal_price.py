from __future__ import annotations

import unittest
from datetime import date, timedelta
from types import SimpleNamespace

from ozon_app.models import ProductResult
from ozon_app.optimal_price import (
    LOOKBACK_DAYS,
    MIN_DEMAND_DAYS,
    OptimizerAssumptions,
    demand_average,
    ladder_problems,
    optimize_product,
)
from ozon_app.order_demand import DemandDay


def result(*, price=350.0, units=100.0, material=40.0, labor=20.0):
    revenue = price * units
    commission = -0.15 * revenue
    other_costs = 3000.0
    return ProductResult(
        article="A1", name="Тестовый горшок", material_cost=material, labor_cost=labor,
        units=units, revenue_no_points=revenue, commission=commission, processing=-other_costs,
        financial_result=revenue + commission - other_costs, automatic_ceiling_price=price,
    )


class OptimalPriceEngineTests(unittest.TestCase):
    def test_constant_elasticity_optimum_matches_analytical_peaks(self):
        # При цене P удельная прибыль = 0.79P−90, спрос = 10×(P/350)^−e.
        # Для e>1 максимум P* = e×90 / ((e−1)×0.79).
        for elasticity, expected in ((1.5, 342), (2.0, 228), (3.0, 171)):
            with self.subTest(elasticity=elasticity):
                out = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(elasticity=elasticity))
                self.assertEqual(out.status, "ok")
                self.assertEqual(out.optimum_seller_price, expected)
                self.assertIn(350.0, [point.seller_price for point in out.curve])
                self.assertAlmostEqual(out.base_daily_profit, 1865.0, places=5)
                self.assertGreater(out.delta_daily_profit, 0)
                self.assertAlmostEqual(out.delta_daily_profit, out.optimum_daily_profit - out.base_daily_profit)
                self.assertGreater(out.optimum_daily_units, 0)
                self.assertGreater(out.base_profit_per_unit, 0)

    def test_lower_elasticity_allows_higher_price(self):
        low = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(elasticity=1.5))
        high = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(elasticity=3.0))
        self.assertGreater(low.optimum_seller_price, high.optimum_seller_price)
        self.assertEqual(high.optimum_seller_price, 171)

    def test_elasticity_at_or_below_one_has_no_finite_internal_optimum(self):
        for elasticity in (0.0, 0.5, 1.0):
            with self.subTest(elasticity=elasticity):
                out = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(elasticity=elasticity))
                self.assertEqual(out.status, "no_finite_optimum")
                self.assertEqual(out.optimum_seller_price, out.price_ceiling)
                self.assertIn("конечного внутреннего оптимума нет", out.reason)

    def test_uncertainty_band_contains_scenario_optimum(self):
        out = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(elasticity=2.0, uncertainty=.3))
        self.assertEqual(out.status, "ok")
        self.assertLessEqual(out.low_optimum_seller_price, out.optimum_seller_price)
        self.assertLessEqual(out.optimum_seller_price, out.high_optimum_seller_price)
        self.assertLess(out.low_optimum_seller_price, out.high_optimum_seller_price)
        # Меньшая эластичность допускает более высокую цену.
        self.assertEqual(out.high_optimum_seller_price, 277.0)
        self.assertEqual(out.low_optimum_seller_price, 202.0)

    def test_planned_profitability_is_the_same_scenario_profitability_as_ladder(self):
        from ozon_app.calculator import calculate_scenario
        out = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(elasticity=2.0))
        expected = calculate_scenario(result(), .06, out.optimum_average_price).profitability
        self.assertAlmostEqual(out.optimum_profitability, expected)
        self.assertAlmostEqual(out.optimum_profitability, 90.12 / 60.0, places=3)

    def test_ladder_checks_strict_growth_by_volume_inside_category_only(self):
        valid = ladder_problems([("small", "Без ручек", 5, 100), ("large", "Без ручек", 10, 120)])
        self.assertEqual(valid, {})
        violated = ladder_problems([("small", "Без ручек", 5, 120), ("large", "Без ручек", 10, 100)])
        self.assertIn("не выше предыдущего 5 л", violated["large"])
        self.assertIn("не ниже следующего 10 л", violated["small"])
        equal = ladder_problems([("a", "Одна", 5, 100), ("b", "Одна", 10, 100)])
        self.assertIn("b", equal)
        # Существующее правило пока сравнивает только одинаковые категории:
        # несравнимые категории не получают фиктивной оценки соблюдения.
        cross = ladder_problems([("no_handles", "Без ручек", 10, 120), ("handles", "С ручками", 10, 100)])
        self.assertEqual(cross, {})

    def test_demand_adjustment_scales_expected_profit_but_not_optimal_price(self):
        normal = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions())
        seasonal = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(demand_adjustment_percent=25))
        self.assertEqual(seasonal.optimum_seller_price, normal.optimum_seller_price)
        self.assertAlmostEqual(seasonal.optimum_daily_profit, normal.optimum_daily_profit * 1.25)
        self.assertAlmostEqual(seasonal.base_daily_profit, normal.base_daily_profit * 1.25)

    def test_competitor_context_is_only_a_warning_not_a_price_constraint(self):
        base = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions())
        cheaper = optimize_product(result(), .06, 350.0, 10.0, 28, OptimizerAssumptions(), competitor_min=150, wb_min=120)
        self.assertEqual(cheaper.optimum_seller_price, base.optimum_seller_price)
        self.assertIn("выше минимальной цены конкурента Ozon", cheaper.reason)
        self.assertIn("выше минимальной цены WB", cheaper.reason)
        self.assertEqual(cheaper.competitor_min, 150)

    def test_no_fabricated_optimum_when_data_is_missing(self):
        cases = [
            (result(), None, 10, 28, "missing_price"),
            (result(units=0), 350, 10, 28, "no_sales"),
            (result(material=0, labor=0), 350, 10, 28, "missing_cost"),
            (result(), 350, 10, MIN_DEMAND_DAYS - 1, "insufficient_history"),
            (result(), 350, None, 0, "insufficient_history"),
        ]
        for item, price, qty, days, status in cases:
            with self.subTest(status=status):
                out = optimize_product(item, .06, price, qty, days, OptimizerAssumptions())
                self.assertEqual(out.status, status)
                self.assertIsNone(out.optimum_seller_price)
                self.assertEqual(out.curve, ())
                self.assertFalse(out.sufficient)

    def test_price_and_demand_inputs_must_be_finite_and_valid(self):
        for assumptions in (
            OptimizerAssumptions(elasticity=-.1),
            OptimizerAssumptions(elasticity=11),
            OptimizerAssumptions(elasticity=2, uncertainty=.5, price_band_percent=0),
            OptimizerAssumptions(elasticity=2, demand_adjustment_percent=-95),
            OptimizerAssumptions(elasticity=9, uncertainty=2),
        ):
            with self.subTest(assumptions=assumptions):
                with self.assertRaises(ValueError):
                    assumptions.validated()
        out = optimize_product(result(), .06, float("nan"), 10, 28)
        self.assertEqual(out.status, "missing_price")

    def test_demand_average_uses_only_complete_future_closed_days_in_window(self):
        today = date(2026, 12, 26)
        raw = []
        for offset in range(1, LOOKBACK_DAYS + 4):
            day = today - timedelta(days=offset)
            raw.append(DemandDay(day, 10, 8, 8, 1, 1, True, "FBO и FBS проверены"))
        raw.append(DemandDay(today, 999, 1, 0, 0, 1, False, "Сегодня"))
        raw.append(DemandDay(today - timedelta(days=2), 99, 1, 1, 0, 0, False, "Нет проверки FBS"))
        fake = SimpleNamespace(days=lambda articles, today: raw)
        average, days = demand_average(fake, "A1", today)
        self.assertEqual(days, LOOKBACK_DAYS)
        self.assertAlmostEqual(average, 10.0)
        self.assertIsNone(demand_average(None, "A1", today)[0])


if __name__ == "__main__":
    unittest.main()

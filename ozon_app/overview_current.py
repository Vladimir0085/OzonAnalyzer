"""Current-price estimates for the Overview table.

Historical average and ceiling prices describe the selected period.  The
current estimate applies the period's observed average discount ratio to the
latest seller price received from Ozon API.  Profitability uses the same
scenario mechanics as the Scenario and Price Ladder tabs.
"""
from __future__ import annotations

from dataclasses import dataclass

from .calculator import calculate_scenario
from .models import ProductResult


@dataclass(frozen=True, slots=True)
class CurrentOverviewMetrics:
    ceiling_price: float | None
    average_price: float | None
    profitability: float | None


@dataclass(frozen=True, slots=True)
class PlannedOverviewMetrics:
    ceiling_price: float | None
    average_price: float | None
    profitability: float | None


def current_ceiling_prices(db, account_id: str | None) -> dict[str, float]:
    """Latest seller price per article for the active Ozon account, in rubles."""
    if not account_id:
        return {}
    from .price_monitor_storage import latest_prices
    from .seller_prices import SELLER_PRICE
    return {
        str(row["article"]): float(row["price_kopecks"]) / 100.0
        for row in latest_prices(db, str(account_id))
        if row["kind"] == SELLER_PRICE
    }


def current_overview_metrics(
    result: ProductResult,
    tax_rate: float,
    current_ceiling_price: float | None,
) -> CurrentOverviewMetrics:
    current = float(current_ceiling_price) if current_ceiling_price is not None else None
    if current is not None and current <= 0:
        current = None
    period_average = result.average_price()
    period_ceiling = result.ceiling_price
    current_average = None
    profitability = None
    if (
        current is not None
        and period_average is not None
        and period_ceiling is not None
        and period_ceiling > 0
        and period_average > 0
    ):
        current_average = period_average / period_ceiling * current
        profitability = calculate_scenario(result, tax_rate, current_average).profitability
    return CurrentOverviewMetrics(current, current_average, profitability)


def planned_overview_metrics(
    result: ProductResult,
    tax_rate: float,
    planned_ceiling_price: float | None,
) -> PlannedOverviewMetrics:
    """Profitability for an entered ceiling price using the observed average discount.

    Unlike ``current_overview_metrics``, this uses the user's planned ceiling
    price rather than the latest API price. The period's average/ceiling ratio
    gives the expected average sale price: planned × period average / period
    ceiling. Profitability then uses the same scenario as the Scenario tab.
    """
    planned = float(planned_ceiling_price) if planned_ceiling_price is not None else None
    if planned is not None and planned <= 0:
        planned = None
    period_average = result.average_price()
    period_ceiling = result.ceiling_price
    expected_average = None
    profitability = None
    if (
        planned is not None
        and period_average is not None
        and period_ceiling is not None
        and period_average > 0
        and period_ceiling > 0
    ):
        expected_average = planned * period_average / period_ceiling
        profitability = calculate_scenario(result, tax_rate, expected_average).profitability
    return PlannedOverviewMetrics(planned, expected_average, profitability)

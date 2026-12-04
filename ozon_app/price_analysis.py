from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .models import RunCalculation, RunSummary
from .trends import build_trend_points


@dataclass(frozen=True, slots=True)
class PriceAnalysisPoint:
    run_id: int
    period: str
    price: float | None
    units: float
    net_profit: float
    profitability: float | None
    ceiling_price: float | None = None
    ceiling_price_provisional: bool = False


def build_price_analysis_points(
    runs: list[RunSummary],
    articles: set[str],
    load_calculation: Callable[[int], RunCalculation],
) -> list[PriceAnalysisPoint]:
    if not articles:
        return []

    points = []
    for report in build_trend_points(runs):
        calculation = load_calculation(report.run_id)
        products = [product for product in calculation.products if product.article in articles]
        if not products:
            continue
        units = sum(product.units for product in products)
        revenue = sum(product.revenue_including_points for product in products)
        cost = sum(product.cost_sold for product in products)
        net_profit = sum(product.net_profit(calculation.tax_rate) for product in products)
        ceiling_products = products if len(articles) == 1 else [product for product in products if product.units > 0]
        ceiling = None
        if len(articles) == 1:
            ceiling = products[0].ceiling_price
        elif ceiling_products and all(product.ceiling_price is not None for product in ceiling_products):
            ceiling = sum(product.ceiling_price * product.units for product in ceiling_products) / sum(
                product.units for product in ceiling_products
            )
        provisional = ceiling is not None and any(product.automatic_ceiling_price is not None for product in ceiling_products)
        points.append(PriceAnalysisPoint(
            report.run_id, report.label, revenue / units if units > 0 else None,
            units, net_profit, net_profit / cost if units > 0 and cost > 0 else None, ceiling, provisional,
        ))
    return points


def axis_bounds(values: Iterable[float], *, include_zero: bool = False) -> tuple[float, float]:
    values = list(values)
    if not values:
        return 0.0, 1.0
    if include_zero:
        values.append(0.0)
    lower, upper = min(values), max(values)
    padding = (upper - lower) * 0.08 or abs(upper) * 0.05 or 1.0
    if include_zero and lower == 0:
        return 0.0, upper + padding
    if include_zero and upper == 0:
        return lower - padding, 0.0
    return lower - padding, upper + padding

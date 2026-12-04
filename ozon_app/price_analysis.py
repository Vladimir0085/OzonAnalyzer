from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .models import ProductResult, RunCalculation, RunSummary
from .trends import build_trend_points


METRICS = {
    "Объём продаж, шт.": "units",
    "Чистая прибыль, ₽": "net_profit",
    "Доходность, %": "profitability",
}
PRICE_LABEL = "Средняя цена продажи, ₽"
CEILING_PRICE_LABEL = "Предельная цена, ₽"


@dataclass(frozen=True, slots=True)
class PriceAnalysisPoint:
    run_id: int
    period: str
    price: float | None
    units: float
    net_profit: float
    profitability: float | None
    ceiling_price: float | None = None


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
        points.append(_price_point(report.run_id, report.label, products, calculation.tax_rate, len(articles) == 1))
    return points


def build_price_analysis_by_product(
    runs: list[RunSummary],
    articles: set[str],
    load_calculation: Callable[[int], RunCalculation],
) -> dict[str, list[PriceAnalysisPoint]]:
    points: dict[str, list[PriceAnalysisPoint]] = {article: [] for article in articles}
    if not points:
        return points

    for report in build_trend_points(runs):
        calculation = load_calculation(report.run_id)
        for product in calculation.products:
            if product.article in points:
                points[product.article].append(
                    _price_point(report.run_id, report.label, [product], calculation.tax_rate, True)
                )
    return points


def _price_point(
    run_id: int, period: str, products: list[ProductResult], tax_rate: float, single_article: bool,
) -> PriceAnalysisPoint:
    units = sum(product.units for product in products)
    revenue = sum(product.revenue_including_points for product in products)
    cost = sum(product.cost_sold for product in products)
    net_profit = sum(product.net_profit(tax_rate) for product in products)
    ceiling = None
    if single_article:
        ceiling = products[0].ceiling_price
    else:
        sold_products = [product for product in products if product.units > 0]
        if sold_products and all(product.ceiling_price is not None for product in sold_products):
            ceiling = sum(product.ceiling_price * product.units for product in sold_products) / sum(
                product.units for product in sold_products
            )
    return PriceAnalysisPoint(
        run_id, period, revenue / units if units > 0 else None,
        units, net_profit, net_profit / cost if units > 0 and cost > 0 else None, ceiling,
    )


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

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime

from .analysis_price_history import AnalysisPrices, checked_text, date_range, day_end
from .order_demand import DemandDay
from .models import ProductResult, RunCalculation, RunSummary
from .trends import build_trend_points


METRICS = {
    "Объём продаж, шт.": "units",
    "Чистая прибыль, ₽": "net_profit",
    "Доходность, %": "profitability",
}
PRICE_LABEL = "Средняя цена продажи, ₽"
CEILING_PRICE_LABEL = "Предельная цена, ₽"
SITE_PRICE_LABEL = "Цена на сайте Ozon, ₽"


@dataclass(frozen=True, slots=True)
class PriceAnalysisPoint:
    run_id: int | None
    period: str
    price: float | None
    units: float | None
    net_profit: float | None
    profitability: float | None
    ceiling_price: float | None = None
    site_price: float | None = None
    source: str = ""
    seller_checked: str = ""
    site_checked: str = ""
    at: datetime | None = None
    start: date | None = None
    account: str | None = None
    monitored: bool = False
    comparable: bool = True
    seller_marker: bool = True
    site_marker: bool = True
    demand: DemandDay | None = None

    @property
    def ordered(self):
        return self.demand.units if self.demand else None


def build_price_analysis_points(
    runs: list[RunSummary], articles: set[str], load_calculation: Callable[[int], RunCalculation],
    history: AnalysisPrices | None = None,
) -> list[PriceAnalysisPoint]:
    if not articles:
        return []
    points = []
    summaries = {r.id: r for r in runs}
    single = next(iter(articles)) if len(articles) == 1 else None
    for report in build_trend_points(runs):
        calculation = load_calculation(report.run_id)
        products = [product for product in calculation.products if product.article in articles]
        point = _price_point(summaries[report.run_id], report.label, products, calculation.tax_rate, single, history)
        if point is not None:
            points.append(point)
    return points


def build_price_analysis_by_product(
    runs: list[RunSummary], articles: set[str], load_calculation: Callable[[int], RunCalculation],
    history: AnalysisPrices | None = None,
) -> dict[str, list[PriceAnalysisPoint]]:
    points = {article: [] for article in articles}
    if not points:
        return points
    summaries = {r.id: r for r in runs}
    for report in build_trend_points(runs):
        calculation = load_calculation(report.run_id)
        catalog = {product.article: product for product in calculation.products}
        for article in articles:
            products = [catalog[article]] if article in catalog else []
            point = _price_point(summaries[report.run_id], report.label, products, calculation.tax_rate, article, history)
            if point is not None:
                points[article].append(point)
    return points


def _price_point(run, period, products: list[ProductResult], tax_rate, single, history):
    start, end = date_range(run)
    weights = ([(single, products[0] if products else None, 1)] if single else
               [(p.article, p, p.units) for p in products if p.units > 0])
    money, site, seller_times, site_times, sources = [], [], [], [], set()
    monitored, comparable, found = False, True, False
    for article, product, weight in weights:
        use_api, event, changed = history.resolve(run, article) if history else (False, None, False)
        monitored |= use_api
        found |= event is not None
        if use_api:
            seller_check = event.seller if event else None
            site_check = event.site if event else None
            if seller_check:
                money.append(seller_check.price / 100 * weight)
                seller_times.append(seller_check.checked_at)
                sources.add("Ozon")
            else:
                sources.add("Нет проверки цены продавца")
            if site_check:
                site.append(site_check.price / 100 * weight)
                site_times.append(site_check.checked_at)
            comparable &= bool(seller_check and not changed)
        elif product:
            if product.ceiling_price is not None:
                money.append(product.ceiling_price * weight)
            sources.add("Вручную" if product.manual_ceiling_price is not None else
                        "Из начислений" if product.automatic_ceiling_price is not None else "Нет цены в отчёте")
    if not products and not found:
        return None
    total_weight = sum(w for _, _, w in weights)
    ceiling = sum(money) / total_weight if total_weight and len(money) == len(weights) else None
    site_price = sum(site) / total_weight if total_weight and len(site) == len(weights) else None
    units = sum(p.units for p in products) if products else None
    revenue = sum(p.revenue_including_points for p in products)
    cost = sum(p.cost_sold for p in products)
    net = sum(p.net_profit(tax_rate) for p in products) if products else None
    return PriceAnalysisPoint(
        run.id, period, revenue / units if units and units > 0 else None, units, net,
        net / cost if units and units > 0 and cost > 0 else None, ceiling, site_price, " / ".join(sorted(sources)),
        checked_text(seller_times), checked_text(site_times), day_end(end) if end else None,
        start, history.account(run) if history else None, monitored, comparable and not (monitored and len(sources) > 1),
    )


def with_price_checks(reports, history, article, years=None):
    """Table: period-end prices plus uncovered checks. Chart: exact intraperiod changes as well.

    Financial amounts stay on a single report row. A price check has no units or profit.
    """
    if not history or not article:
        return reports, reports
    table, chart = list(reports), []
    drawn_seller, drawn_site = set(), set()
    for account, book in history.journals.items():
        coverage = sorted((p.start, p.at.date()) for p in reports if p.at and p.start and p.account == account)
        # Reports can overlap; combine before looking up each observed date.
        periods = []
        for start, end in coverage:
            if periods and start <= periods[-1][1]:
                periods[-1] = (periods[-1][0], max(end, periods[-1][1]))
            else:
                periods.append((start, end))
        index = 0
        for event in book.visible_events(article, years):
            day = event.at.date()
            while index < len(periods) and periods[index][1] < day:
                index += 1
            covered = index < len(periods) and periods[index][0] <= day
            if not covered and account != history.active:
                continue
            seller, site = event.seller, event.site
            point = PriceAnalysisPoint(
                None, event.at.strftime("%d.%m.%Y %H:%M:%S"), None, None, None, None,
                seller.price / 100 if seller else None, site.price / 100 if site else None,
                "Проверка Ozon", checked_text([seller.checked_at]) if seller else "",
                checked_text([site.checked_at]) if site else "", event.at, day, account, True, False,
                bool(seller and seller.checked_at == event.at), bool(site and site.checked_at == event.at),
            )
            chart.append(point)
            if point.seller_marker:
                drawn_seller.add((account, event.at))
            if point.site_marker:
                drawn_site.add((account, event.at))
            if not covered:
                table.append(point)
    for point in reports:
        book = history.journals.get(point.account)
        event = book.at(article, point.at) if book and point.at and point.monitored else None
        if event:
            # Only omit the period-end marker if the actual check is visible.
            point = replace(point, seller_marker=bool(event.seller and
                            (point.account, event.seller.checked_at) not in drawn_seller),
                            site_marker=bool(event.site and (point.account, event.site.checked_at) not in drawn_site))
        chart.append(point)
    by_time = lambda p: p.at.timestamp() if p.at else float("-inf")
    return sorted(table, key=by_time), sorted(chart, key=by_time)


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

"""Прозрачный сценарный расчёт «Оптимальная цена».

Это не прогноз спроса, обученный на продажах, и не команда изменения цены.
Пользователь задаёт эластичность спроса по цене; расчёт показывает, какую
прибыль даст каждый допустимый уровень цены при этом допущении.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil, floor, isfinite
from collections import defaultdict
from collections.abc import Iterable

from .calculator import calculate_scenario
from .models import ProductResult


MIN_DEMAND_DAYS = 14
LOOKBACK_DAYS = 28
DEFAULT_ELASTICITY = 2.0
DEFAULT_UNCERTAINTY = 0.3
DEFAULT_DEMAND_ADJUSTMENT_PERCENT = 0.0
DEFAULT_PRICE_BAND_PERCENT = 90.0
MAX_ELASTICITY = 10.0


@dataclass(frozen=True, slots=True)
class OptimizerAssumptions:
    """Допущения пользователя, не факты о рынке."""

    elasticity: float = DEFAULT_ELASTICITY
    uncertainty: float = DEFAULT_UNCERTAINTY
    demand_adjustment_percent: float = DEFAULT_DEMAND_ADJUSTMENT_PERCENT
    price_band_percent: float = DEFAULT_PRICE_BAND_PERCENT

    def validated(self) -> "OptimizerAssumptions":
        values = {
            "эластичность": self.elasticity,
            "неопределённость эластичности": self.uncertainty,
            "поправка спроса": self.demand_adjustment_percent,
            "диапазон цен": self.price_band_percent,
        }
        for label, value in values.items():
            if not isinstance(value, (int, float)) or not isfinite(float(value)):
                raise ValueError(f"Некорректное значение: {label}.")
        if not 0 <= self.elasticity <= MAX_ELASTICITY:
            raise ValueError(f"Эластичность должна быть от 0 до {MAX_ELASTICITY:g}.")
        if self.uncertainty < 0 or self.elasticity + self.uncertainty > MAX_ELASTICITY:
            raise ValueError("Неопределённость должна оставлять эластичность в допустимых границах.")
        if not -90 <= self.demand_adjustment_percent <= 300:
            raise ValueError("Поправка спроса должна быть от −90 до +300%.")
        if not 0 < self.price_band_percent <= 90:
            raise ValueError("Диапазон цен должен быть больше 0 и не более 90%.")
        return self


@dataclass(frozen=True, slots=True)
class PricePoint:
    seller_price: float
    average_price: float
    daily_units: float
    daily_revenue: float
    net_profit_per_unit: float
    daily_profit: float
    profitability: float | None


@dataclass(frozen=True, slots=True)
class ProductOptimization:
    article: str
    name: str
    status: str
    reason: str
    base_seller_price: float | None = None
    base_average_price: float | None = None
    observed_daily_units: float | None = None
    demand_days: int = 0
    unit_cost: float | None = None
    base_profit_per_unit: float | None = None
    base_daily_profit: float | None = None
    elasticity: float | None = None
    optimum_seller_price: float | None = None
    optimum_average_price: float | None = None
    optimum_daily_units: float | None = None
    optimum_daily_profit: float | None = None
    optimum_profitability: float | None = None
    delta_daily_profit: float | None = None
    low_optimum_seller_price: float | None = None
    high_optimum_seller_price: float | None = None
    price_floor: float | None = None
    price_ceiling: float | None = None
    competitor_min: float | None = None
    wb_min: float | None = None
    assumptions: OptimizerAssumptions | None = None
    curve: tuple[PricePoint, ...] = ()

    @property
    def sufficient(self) -> bool:
        return self.status in {"ok", "lower_boundary", "upper_boundary", "no_finite_optimum"}

    @property
    def boundary(self) -> bool:
        return self.status in {"lower_boundary", "upper_boundary", "no_finite_optimum"}


def _candidate_prices(base_seller_price: float, band_percent: float) -> tuple[float, ...]:
    low = max(1.0, base_seller_price * (1 - band_percent / 100))
    high = max(low, base_seller_price * (1 + band_percent / 100))
    # Цены Ozon задаются в целых рублях; текущую цену добавляем отдельно,
    # чтобы базовая прибыль всегда была частью сравнения.
    values = {float(price) for price in range(ceil(low), floor(high) + 1)}
    values.add(float(base_seller_price))
    return tuple(sorted(value for value in values if value > 0))


def _evaluate_point(
    result: ProductResult,
    tax_rate: float,
    base_average_price: float,
    baseline_daily_units: float,
    elasticity: float,
    base_seller_price: float,
    seller_price: float,
) -> PricePoint:
    ratio = base_average_price / base_seller_price
    planned_average = seller_price * ratio
    daily_units = baseline_daily_units * (seller_price / base_seller_price) ** (-elasticity)
    scenario = calculate_scenario(result, tax_rate, planned_average)
    profit_per_unit = float(scenario.net_profit_per_unit or 0.0)
    return PricePoint(
        seller_price=seller_price,
        average_price=planned_average,
        daily_units=daily_units,
        daily_revenue=planned_average * daily_units,
        net_profit_per_unit=profit_per_unit,
        daily_profit=profit_per_unit * daily_units,
        profitability=scenario.profitability,
    )


def _best_point(points: tuple[PricePoint, ...], base_seller_price: float) -> PricePoint:
    return max(points, key=lambda point: (round(point.daily_profit, 6), -abs(point.seller_price - base_seller_price)))


def demand_average(order_demand, article: str, today, *, lookback_days: int = LOOKBACK_DAYS) -> tuple[float | None, int]:
    """Средние заказы в день только по полным закрытым дням последних lookback_days.

    Это наблюдаемая база спроса, а не оценка влияния цены. Дни без заказов
    входят нулями, если регистр подтвердил их полноту.
    """
    from datetime import timedelta

    if order_demand is None:
        return None, 0
    days = order_demand.days([article], today=today)
    start = today - timedelta(days=lookback_days)
    usable = [day.units for day in days if day.complete and day.units is not None and start <= day.day < today]
    if not usable:
        return None, 0
    return sum(usable) / len(usable), len(usable)


def ladder_problems(entries: Iterable[tuple[str, str, float, float | None]]) -> dict[str, str]:
    """Нарушения строгого роста цены с объёмом внутри одной категории.

    ``entries``: (артикул, категория, объём, цена). Возвращаются только
    артикулы с нарушением; отсутствие артикула в результате — не нарушение.
    Это та же соседняя проверка строгого неравенства, что в ``build_ladder``,
    но для произвольного набора цен (например, рекомендованных сценарием).
    Правила между разными категориями здесь намеренно не выдумываются.
    """
    by_category: dict[str, list[tuple[str, float, float | None]]] = defaultdict(list)
    for article, category, volume, price in entries:
        by_category[category or "Без категории"].append((str(article), float(volume), price))
    result: dict[str, str] = {}
    for rows in by_category.values():
        rows.sort(key=lambda item: (item[1], item[0]))
        problems: dict[str, list[str]] = defaultdict(list)
        for i, (article, volume, price) in enumerate(rows):
            if price is None:
                continue
            if i > 0 and rows[i - 1][2] is not None and price <= rows[i - 1][2]:
                problems[article].append(f"не выше предыдущего {rows[i - 1][1]:g} л")
                problems[rows[i - 1][0]].append(f"не ниже следующего {volume:g} л")
            if i + 1 < len(rows) and rows[i + 1][2] is not None and price >= rows[i + 1][2]:
                problems[article].append(f"не ниже следующего {rows[i + 1][1]:g} л")
                problems[rows[i + 1][0]].append(f"не выше предыдущего {volume:g} л")
        for article, messages in problems.items():
            result[article] = "; ".join(dict.fromkeys(messages))
    return result


def optimize_product(
    result: ProductResult,
    tax_rate: float,
    current_seller_price: float | None,
    observed_daily_units: float | None,
    demand_days: int,
    assumptions: OptimizerAssumptions | None = None,
    *,
    competitor_min: float | None = None,
    wb_min: float | None = None,
) -> ProductOptimization:
    """Подобрать цену продавца в ±price_band_percent при заданной эластичности.

    Эластичность e — модуль изменения спроса в процентах на 1% изменения
    фактической средней цены: Q = Q0 × (P / P0)^(−e). Отрицательные
    эластичности не рассматриваются. При e ≤ 1 в постоянной эластичности
    нет конечного внутреннего оптимума: прибыль растёт до верхней границы
    выбранного диапазона, и это явно отмечается.
    """
    assumptions = (assumptions or OptimizerAssumptions()).validated()
    article, name = result.article, result.name
    average = result.average_price()
    period_ceiling = result.ceiling_price
    base_fields = dict(
        article=article, name=name, unit_cost=result.total_cost, assumptions=assumptions,
        elasticity=assumptions.elasticity, competitor_min=competitor_min, wb_min=wb_min,
        demand_days=demand_days, observed_daily_units=observed_daily_units,
    )

    def insufficient(status: str, reason: str, **extra) -> ProductOptimization:
        return ProductOptimization(status=status, reason=reason, **{**base_fields, **extra})

    if current_seller_price is None or not isfinite(float(current_seller_price)) or float(current_seller_price) <= 0:
        return insufficient("missing_price", "Нет текущей цены продавца из Ozon Seller API.")
    base_seller = float(current_seller_price)
    if base_seller < 1:
        return insufficient("missing_price", "Цена продавца должна быть положительной.")
    if result.units <= 0 or average is None or average <= 0:
        return insufficient("no_sales", "В выбранном отчёте нет продаж товара для расчёта удельной экономики.", base_seller_price=base_seller)
    if period_ceiling is None or period_ceiling <= 0:
        return insufficient("missing_period_price", "В периоде нет подтверждённой цены продавца для пересчёта средней цены.", base_seller_price=base_seller)
    if result.total_cost <= 0:
        return insufficient("missing_cost", "В отчёте не заполнена полная себестоимость единицы.", base_seller_price=base_seller)
    if demand_days < MIN_DEMAND_DAYS or observed_daily_units is None:
        return insufficient(
            "insufficient_history",
            f"Нужно не менее {MIN_DEMAND_DAYS} полных закрытых дней заказов; доступно {demand_days}.",
            base_seller_price=base_seller,
        )
    adjusted_units = float(observed_daily_units) * (1 + assumptions.demand_adjustment_percent / 100)
    if adjusted_units <= 0:
        return insufficient("no_demand", "Скорректированная база спроса равна нулю или отрицательна.", base_seller_price=base_seller)

    base_average = average / period_ceiling * base_seller
    prices = _candidate_prices(base_seller, assumptions.price_band_percent)
    curve = tuple(
        _evaluate_point(result, tax_rate, base_average, adjusted_units, assumptions.elasticity, base_seller, price)
        for price in prices
    )
    baseline = _evaluate_point(result, tax_rate, base_average, adjusted_units, assumptions.elasticity, base_seller, base_seller)
    best = _best_point(curve, base_seller)
    low_price, high_price = prices[0], prices[-1]
    constrained = best.seller_price == low_price or best.seller_price == high_price
    if assumptions.elasticity <= 1 and best.seller_price == high_price:
        status = "no_finite_optimum"
        reason = "При эластичности ≤1 прибыль в этой модели растёт до верхней границы диапазона; конечного внутреннего оптимума нет."
    elif best.seller_price == high_price:
        status = "upper_boundary"
        reason = f"Оптимум упирается в верхнюю границу +{assumptions.price_band_percent:g}% — проверьте диапазон и эластичность."
    elif best.seller_price == low_price:
        status = "lower_boundary"
        reason = f"Оптимум упирается в нижнюю границу −{assumptions.price_band_percent:g}% — проверьте диапазон и эластичность."
    else:
        status = "ok"
        reason = "Внутренний максимум прибыли при заданных допущениях."

    if competitor_min is not None and best.average_price > competitor_min:
        gap = (best.average_price / competitor_min - 1) * 100
        reason += f" Ожидаемая средняя цена выше минимальной цены конкурента Ozon на {gap:.1f}%; выгода от этого не учтена."
    if wb_min is not None and best.average_price > wb_min:
        reason += " Ожидаемая средняя цена выше минимальной цены WB; реакция покупателей на это не оценена."

    def bounded_optimum(elasticity: float) -> float:
        points = tuple(
            _evaluate_point(result, tax_rate, base_average, adjusted_units, elasticity, base_seller, price)
            for price in prices
        )
        return _best_point(points, base_seller).seller_price

    low_elasticity = max(0.0, assumptions.elasticity - assumptions.uncertainty)
    high_elasticity = min(MAX_ELASTICITY, assumptions.elasticity + assumptions.uncertainty)
    band = {bounded_optimum(low_elasticity), bounded_optimum(assumptions.elasticity), bounded_optimum(high_elasticity)}
    return ProductOptimization(
        status=status,
        reason=reason,
        base_seller_price=base_seller,
        base_average_price=base_average,
        base_profit_per_unit=baseline.net_profit_per_unit,
        base_daily_profit=baseline.daily_profit,
        optimum_seller_price=best.seller_price,
        optimum_average_price=best.average_price,
        optimum_daily_units=best.daily_units,
        optimum_daily_profit=best.daily_profit,
        optimum_profitability=best.profitability,
        delta_daily_profit=best.daily_profit - baseline.daily_profit,
        low_optimum_seller_price=min(band),
        high_optimum_seller_price=max(band),
        price_floor=low_price,
        price_ceiling=high_price,
        curve=curve,
        **base_fields,
    )

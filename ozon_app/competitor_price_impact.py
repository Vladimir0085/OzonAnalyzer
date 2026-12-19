"""Описательная оценка связи цены конкурента с нашими заказами (не причинный вывод)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import mean, median

from .order_files import status_group
from .seller_reports import _MOSCOW


MIN_ALIGNED_DAYS = 14
MIN_DAYS_PER_BUCKET = 3


@dataclass(frozen=True)
class ImpactDay:
    day: date
    our_kopecks: float
    competitor_min_kopecks: float
    competitor_median_kopecks: float
    cheaper_count: int
    orders: int
    gap_percent: float  # >0: наш дороже минимального конкурента


@dataclass(frozen=True)
class ProductImpact:
    article: str
    name: str
    status: str
    reason: str
    aligned_days: int
    cheaper_days: int
    other_days: int
    cheaper_avg: float | None = None
    other_avg: float | None = None
    lost_units_per_day: float = 0.0
    lost_revenue_per_day_kopecks: float | None = None
    lost_profit_per_day_kopecks: float | None = None
    days: tuple[ImpactDay, ...] = field(default_factory=tuple)

    @property
    def sufficient(self) -> bool:
        return self.status == "ok"


def _date_of(value: str, *, local_wall=False) -> date:
    stamp = datetime.fromisoformat(value)
    if local_wall:
        return stamp.date()
    if stamp.tzinfo is not None:
        return stamp.astimezone(_MOSCOW).date()
    return stamp.date()


def analyze_competitor_impact(db, client: str | None) -> list[ProductImpact]:
    """Сопоставить закрытые московские дни, где есть наши цены, конкуренты и заказы.

    Результат — наблюдаемая связь, а не доказательство причинности. Если истории
    недостаточно, численная оценка потерь намеренно не рассчитывается.
    """
    if not client:
        return []
    with db.read() as con:
        products = {r["article"]: (r["name"], r["material_cost"], r["labor_cost"])
                    for r in con.execute("SELECT article,name,material_cost,labor_cost FROM products")}
        order_rows = con.execute(
            "SELECT article,accepted,qty,status FROM ozon_order_lines WHERE client=?", (str(client),),
        ).fetchall()
        coverage = {r["day"]: r["checked_on"] for r in con.execute(
            "SELECT day,MAX(COALESCE(checked_on,'')) checked_on FROM ozon_order_days WHERE client=? GROUP BY day",
            (str(client),),
        )}
        own_rows = con.execute(
            "SELECT article,observed_at,price_kopecks FROM ozon_price_observations "
            "WHERE client_id=? AND kind='seller' ORDER BY observed_at,id", (str(client),),
        ).fetchall()
        browser_rows = con.execute(
            "SELECT o.product_id,o.checked_at,o.card_kopecks,c.article,c.pack_qty "
            "FROM browser_price_observations o JOIN browser_price_cards c ON c.product_id=o.product_id "
            "WHERE c.role='competitor' AND o.card_kopecks IS NOT NULL AND c.pack_qty>0",
        ).fetchall()
    orders: dict[str, dict[date, int]] = {}
    for row in order_rows:
        if status_group(row["status"]) == "cancelled":
            continue
        day = _date_of(row["accepted"], local_wall=True)
        orders.setdefault(row["article"], {})[day] = orders.setdefault(row["article"], {}).get(day, 0) + int(row["qty"])
    closed = {date.fromisoformat(day) for day, checked in coverage.items()
              if checked and day and date.fromisoformat(checked) > date.fromisoformat(day)}
    own: dict[str, list[tuple[date, int]]] = {}
    for row in own_rows:
        own.setdefault(row["article"], []).append((_date_of(row["observed_at"]), row["price_kopecks"]))
    # Последнее наблюдение каждой карточки в день; цена за штуку с учётом упаковки.
    comp_raw: dict[tuple[str, str, date], tuple[datetime, int]] = {}
    for row in browser_rows:
        day = _date_of(row["checked_at"])
        stamp = datetime.fromisoformat(row["checked_at"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_MOSCOW)
        key = (row["article"], str(row["product_id"]), day)
        unit = round(int(row["card_kopecks"]) / max(1, int(row["pack_qty"])))
        if key not in comp_raw or stamp > comp_raw[key][0]:
            comp_raw[key] = (stamp, unit)
    comp: dict[str, dict[date, list[int]]] = {}
    for (article, _product, day), (_stamp, unit) in comp_raw.items():
        comp.setdefault(article, {}).setdefault(day, []).append(unit)
    result = []
    for article in sorted(set(products) | set(comp)):
        name = products.get(article, (article, 0, 0))[0]
        series = own.get(article, [])
        days: list[ImpactDay] = []
        for day in sorted(set(comp.get(article, {})) & closed):
            ours = [price for observed, price in series if observed <= day]
            competitors = comp[article].get(day, [])
            if not ours or not competitors:
                continue
            our_price = ours[-1]
            minimum = min(competitors)
            gap = (our_price - minimum) / our_price * 100
            days.append(ImpactDay(
                day, float(our_price), float(minimum), float(median(competitors)),
                sum(value < our_price for value in competitors),
                orders.get(article, {}).get(day, 0), gap,
            ))
        cheaper = [d for d in days if d.gap_percent > 0]
        other = [d for d in days if d.gap_percent <= 0]
        if len(days) < MIN_ALIGNED_DAYS:
            status, reason = "insufficient", f"Совпало только {len(days)} закрытых дней из {MIN_ALIGNED_DAYS} нужных."
        elif len(cheaper) < MIN_DAYS_PER_BUCKET or len(other) < MIN_DAYS_PER_BUCKET:
            status, reason = "insufficient", (
                f"Мало дней для сравнения: конкурент дешевле — {len(cheaper)}, "
                f"не дешевле — {len(other)}; нужно по {MIN_DAYS_PER_BUCKET}."
            )
        else:
            status, reason = "ok", "Наблюдаемая связь; возможны сезонность, акции, реклама и наличие."
            ca, oa = mean(d.orders for d in cheaper), mean(d.orders for d in other)
            lost_units = max(0.0, oa - ca)
            cost = (products.get(article, (article, 0, 0))[1] + products.get(article, (article, 0, 0))[2])
            price = mean(d.our_kopecks for d in cheaper)
            revenue = lost_units * price
            profit = lost_units * (price - cost * 100) if cost > 0 else None
            result.append(ProductImpact(
                article, name, status, reason, len(days), len(cheaper), len(other),
                ca, oa, lost_units, revenue, profit, tuple(days),
            ))
            continue
        result.append(ProductImpact(
            article, name, status, reason, len(days), len(cheaper), len(other), days=tuple(days),
        ))
    return result

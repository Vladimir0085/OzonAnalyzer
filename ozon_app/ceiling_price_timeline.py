from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby

from .seller_prices import SELLER_PRICE, SITE_PRICE


@dataclass(frozen=True, slots=True)
class PriceCheck:
    price: int  # kopecks
    checked_at: datetime


@dataclass(frozen=True, slots=True)
class OzonPricePoint:
    article: str
    at: datetime
    observation_id: int
    seller: PriceCheck | None
    site: PriceCheck | None


def ozon_price_timeline(observations) -> tuple[dict[str, date], list[OzonPricePoint]]:
    """Join seller and site checks without losing changes or changing their timestamps."""
    checks = defaultdict(list)
    first_seller_day = {}
    for row in observations:
        article, kind = row["article"], row["kind"]
        key = article.casefold()
        observed = datetime.fromisoformat(row["observed_at"]).astimezone()
        confirmed = datetime.fromisoformat(row["confirmed_at"]).astimezone()
        if kind == SELLER_PRICE:
            day = observed.date()
            first_seller_day[key] = min(day, first_seller_day.get(key, day))
        for at in (observed, confirmed) if confirmed > observed else (observed,):
            checks[key].append((at, row["id"], article, kind, row["price_kopecks"]))

    points = []
    for history in checks.values():
        known = {}
        for _, daily in groupby(sorted(history), key=lambda item: item[0].date()):
            seen = set()
            for at, observation_id, article, kind, price in daily:
                # Start a new line for another change of the same price within the day.
                if kind in seen and known[kind].price != price:
                    points.append(point)
                    seen.clear()
                known[kind] = PriceCheck(price, at)
                seen.add(kind)
                point = OzonPricePoint(article, at, observation_id, known.get(SELLER_PRICE), known.get(SITE_PRICE))
            points.append(point)
    return first_seller_day, points


def report_price_end(period_start: str, period_end: str, first_seller_day: date | None) -> str | None:
    if first_seller_day is None or period_end < first_seller_day.isoformat():
        return period_end
    if period_start >= first_seller_day.isoformat():
        return None
    return (first_seller_day - timedelta(days=1)).isoformat()

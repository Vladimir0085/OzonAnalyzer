"""Historical, Moscow-confirmed Ozon card prices normalized to one item."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from statistics import median


@dataclass(frozen=True, slots=True)
class CompetitorPricePoint:
    at: datetime
    own_price: float | None
    minimum: float
    median: float
    competitor_count: int


def competitor_price_tooltip(point: CompetitorPricePoint, per_item) -> str:
    """Текст подсказки ценовой точки: каждая цена ровно один раз."""
    return "\n".join((
        f"Проверка Ozon · {point.at.astimezone().strftime('%d.%m.%Y %H:%M:%S')}",
        f"Наша карточка: {per_item(point.own_price)}",
        f"Минимум конкурентов: {per_item(point.minimum)}",
        f"Медиана конкурентов: {per_item(point.median)}",
        f"Подтверждено карточек конкурентов: {point.competitor_count}",
    ))


def competitor_price_history(db, article: str, years: set[int] | None = None) -> list[CompetitorPricePoint]:
    """Build one comparable point per browser collection run for a single SKU.

    Only confirmed Moscow observations are stored in browser_price_observations.
    Card prices are divided by each card's pack quantity so unlike pack sizes can
    be compared fairly. The primary own card follows the same name/ID ordering
    as the competitor directory UI.
    """
    article = str(article or "").strip()
    if not article:
        return []

    with db.read() as con:
        rows = con.execute(
            """
            SELECT o.run_id, o.checked_at, o.card_kopecks, c.product_id,
                   c.role, c.name, c.pack_qty
            FROM browser_price_observations AS o
            JOIN browser_price_cards AS c ON c.product_id = o.product_id
            JOIN browser_price_runs AS r ON r.run_id = o.run_id
            WHERE c.article = ?
              AND c.role IN ('own', 'competitor')
              AND o.card_kopecks > 0
              AND c.pack_qty BETWEEN 1 AND 10000
            ORDER BY o.run_id, c.role, c.name COLLATE NOCASE, c.product_id
            """,
            (article,),
        ).fetchall()

    grouped = defaultdict(lambda: {"own": [], "competitors": [], "stamps": []})
    for row in rows:
        stamp = datetime.fromisoformat(row["checked_at"])
        stamp = stamp.astimezone()
        if years is not None and stamp.year not in years:
            continue
        price_per_item = int(row["card_kopecks"]) / (100 * int(row["pack_qty"]))
        entry = grouped[str(row["run_id"])]
        entry["stamps"].append(stamp)
        if row["role"] == "own":
            entry["own"].append((str(row["name"] or "").casefold(),
                                 str(row["product_id"]), price_per_item))
        else:
            entry["competitors"].append(price_per_item)

    result = []
    for entry in grouped.values():
        competitors = entry["competitors"]
        if not competitors:
            continue
        own_cards = sorted(entry["own"], key=lambda item: (item[0], item[1]))
        result.append(CompetitorPricePoint(
            at=max(entry["stamps"]),
            own_price=own_cards[0][2] if own_cards else None,
            minimum=min(competitors),
            median=float(median(competitors)),
            competitor_count=len(competitors),
        ))
    return sorted(result, key=lambda point: point.at)

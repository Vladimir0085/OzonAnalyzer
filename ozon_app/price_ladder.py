"""Лестница предельных цен: рост цены с увеличением объёма внутри категории."""
from __future__ import annotations
from dataclasses import dataclass
from math import isfinite
import json
import re
import time

OVERRIDES_SETTING = "price_ladder_overrides_v1"
LAST_REFRESH_SETTING = "price_ladder_ozon_refreshed_at_v1"


@dataclass(frozen=True)
class LadderRow:
    article: str
    name: str
    category: str
    volume: float
    ceiling: float | None
    edited: float | None
    value: float | None
    competitor_min: float | None
    violation: bool
    problem: str
    competitor_name: str | None = None
    competitor_url: str | None = None
    # Заготовка для P1.1 Wildberries: карточка-победитель минимума WB.
    wb_min: float | None = None
    wb_name: str | None = None
    wb_url: str | None = None
    own_url: str | None = None
    pack_qty: int | None = None
    site_price: float | None = None
    own_pack_qty: int | None = None
    competitor_lower: bool = False
    expected_site_price: float | None = None
    dumping_price: float | None = None


def volume_of(name: str, article: str = "") -> float:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*л\b", name, re.I)
    if m is None:
        m = re.search(r"Горшок\s+(\d+(?:[.,]\d+)?)", name, re.I)
    return float(m.group(1).replace(",", ".")) if m else 0.0


def load_overrides(db) -> dict[str, float]:
    try:
        raw = json.loads(db.get_setting(OVERRIDES_SETTING, "{}"))
        return {str(k): float(v) for k, v in raw.items() if float(v) > 0 and isfinite(float(v))}
    except (ValueError, TypeError, AttributeError):
        return {}


def save_override(db, article: str, value: float | str) -> float:
    price = float(str(value).replace(",", ".").strip())
    if not isfinite(price) or price <= 0:
        raise ValueError("Укажите положительную цену.")
    overrides = load_overrides(db)
    overrides[article] = price
    db.set_setting(OVERRIDES_SETTING, json.dumps(overrides, ensure_ascii=False))
    return price


def last_refreshed(db) -> float | None:
    """Когда приложение последний раз перечитывало актуальные предельные цены."""
    try:
        value = float(db.get_setting(LAST_REFRESH_SETTING, "") or "")
        return value if value > 0 and isfinite(value) else None
    except (ValueError, TypeError):
        return None


def mark_refreshed(db, now: float | None = None) -> float:
    stamp = time.time() if now is None else float(now)
    db.set_setting(LAST_REFRESH_SETTING, repr(stamp))
    return stamp


def clear_overrides(db) -> int:
    """Вернуть исходные предельные цены для всех строк; вернуть число замен."""
    data = load_overrides(db)
    db.set_setting(OVERRIDES_SETTING, "{}")
    return len(data)


def build_ladder(db, client_id: str | None = None) -> list[LadderRow]:
    overrides = load_overrides(db)
    competitor_min: dict[str, tuple[float, str, str, int]] = {}
    own_urls: dict[str, str] = {}
    own_qty: dict[str, int] = {}
    try:
        from .browser_prices import cards
        for card in cards(db):
            if card["role"] == "own":
                own_urls.setdefault(card["article"], str(card["url"] or ""))
                own_qty.setdefault(card["article"], int(card["pack_qty"] or 1))
                continue
            if card["role"] != "competitor" or card["card_kopecks"] is None:
                continue
            qty = int(card["pack_qty"] or 1)
            if qty > 0:
                unit = int(card["card_kopecks"]) / qty / 100
                a = card["article"]
                current = competitor_min.get(a)
                if current is None or unit < current[0]:
                    competitor_min[a] = (
                        unit, str(card["name"] or ""), str(card["url"] or ""), int(card["pack_qty"] or 1),
                    )
    except Exception:
        competitor_min = {}
        own_urls = {}
        own_qty = {}
    ceilings: dict[str, float] = {}
    site_prices: dict[str, float] = {}
    if client_id:
        # Актуальные наши цены Ozon (Seller API), а не исторические значения
        # отчётов: пользователь меняет цену в кабинете и обновляет её здесь.
        from .price_monitor_storage import latest_prices
        for row in latest_prices(db, str(client_id)):
            if row["kind"] == "seller":
                ceilings[row["article"]] = float(row["price_kopecks"]) / 100
            elif row["kind"] == "site":
                site_prices[row["article"]] = float(row["price_kopecks"]) / 100
    else:
        # Совместимость для расчётов без выбранного кабинета/старых тестов.
        for rec in db.ceiling_price_history(show_archived=False):
            if rec["article"] in ceilings:
                continue
            price = rec["manual_price"] if rec["manual_price"] is not None else rec["automatic_price"]
            if price is not None:
                ceilings[rec["article"]] = float(price)
    with db.read() as con:
        products = con.execute("SELECT article,name,category FROM products WHERE active=1").fetchall()
    rows = []
    for p in products:
        article, name, category = p["article"], p["name"], p["category"] or "Без категории"
        ceiling = ceilings.get(article)
        edited = overrides.get(article)
        value = edited if edited is not None else ceiling
        winner = competitor_min.get(article)
        own_pack = own_qty.get(article)
        lower = bool(winner is not None and value is not None
                     and winner[0] < float(value) / (own_pack or 1))
        site = site_prices.get(article)
        expected_site = (float(value) * site / float(ceiling)
                         if value is not None and site is not None and ceiling else None)
        # Рекомендация для предельной цены продавца: сначала целевая цена сайта
        # на 1 ₽ ниже конкурента за штуку, затем пересчёт через текущее
        # отношение предельная/сайт, чтобы учесть скидку Ozon.
        dumping = ((winner[0] - 1.0) * (own_pack or 1) * float(ceiling) / site
                   if winner is not None and winner[0] > 1.0
                   and ceiling is not None and site is not None and ceiling > 0 and site > 0
                   else None)
        rows.append(LadderRow(
            article, name, category, volume_of(name, article), ceiling, edited, value,
            winner[0] if winner else None, False, "",
            competitor_name=winner[1] if winner else None,
            competitor_url=winner[2] if winner else None,
            own_url=own_urls.get(article) or None,
            pack_qty=winner[3] if winner else None,
            site_price=site_prices.get(article),
            own_pack_qty=own_pack,
            competitor_lower=lower,
            expected_site_price=expected_site,
            dumping_price=dumping,
        ))
    by_cat: dict[str, list[LadderRow]] = {}
    for row in rows:
        by_cat.setdefault(row.category, []).append(row)
    result = []
    for category in sorted(by_cat):
        seq = sorted(by_cat[category], key=lambda r: (r.volume, r.article))
        indexed = list(range(len(seq)))
        problems = {i: [] for i in indexed}
        for i in indexed:
            cur = seq[i].value
            if cur is None:
                continue
            if i > 0 and seq[i-1].value is not None and cur <= seq[i-1].value:
                problems[i].append(f"не выше предыдущего {seq[i-1].volume:g} л")
                problems[i-1].append(f"не ниже следующего {seq[i].volume:g} л")
            if i+1 < len(seq) and seq[i+1].value is not None and cur >= seq[i+1].value:
                problems[i].append(f"не ниже следующего {seq[i+1].volume:g} л")
                problems[i+1].append(f"не выше предыдущего {seq[i].volume:g} л")
        for i,row in enumerate(seq):
            unique=list(dict.fromkeys(problems[i]))
            result.append(LadderRow(
                row.article, row.name, row.category, row.volume, row.ceiling, row.edited, row.value,
                row.competitor_min, bool(unique),
                "; ".join(unique) if unique else ("нет предельной цены" if row.value is None else "в лестнице"),
                competitor_name=row.competitor_name, competitor_url=row.competitor_url,
                wb_min=row.wb_min, wb_name=row.wb_name, wb_url=row.wb_url,
                own_url=row.own_url,
                pack_qty=row.pack_qty,
                site_price=row.site_price,
                own_pack_qty=row.own_pack_qty,
                competitor_lower=row.competitor_lower,
                expected_site_price=row.expected_site_price,
                dumping_price=row.dumping_price,
            ))
    return result

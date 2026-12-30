"""Лестница предельных цен: рост цены с увеличением объёма внутри категории."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from math import ceil, isfinite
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
    dumping_market_price: float | None = None
    dumping_note: str = ""
    site_price_stale: bool = False
    site_price_source: str | None = None
    site_checked_at: str | None = None
    site_change_unconfirmed: bool = False


def volume_of(name: str, article: str = "") -> float:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*л\b", name, re.I)
    if m is None:
        m = re.search(r"Горшок\s+(\d+(?:[.,]\d+)?)", name, re.I)
    return float(m.group(1).replace(",", ".")) if m else 0.0


def round_dumping_to_rubles(value: float) -> int:
    """Обычное математическое округление до целого рубля (половина вверх)."""
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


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


def clear_uploaded_overrides(db, accepted_prices: dict[str, float]) -> list[str]:
    """Reset only manual prices accepted by Ozon; keep failed/unreported edits.

    The price value is checked as well: if the user managed to put a newer
    project price into the setting, an older accepted upload must not erase it.
    """
    overrides = load_overrides(db)
    cleared: list[str] = []
    for article, uploaded_price in accepted_prices.items():
        article = str(article)
        if article in overrides and abs(overrides[article] - float(uploaded_price)) < 0.005:
            overrides.pop(article)
            cleared.append(article)
    if cleared:
        db.set_setting(OVERRIDES_SETTING, json.dumps(overrides, ensure_ascii=False))
    return cleared


def build_ladder(db, client_id: str | None = None, *, now: datetime | None = None) -> list[LadderRow]:
    overrides = load_overrides(db)
    try:
        from .wb_prices import competitors_by_article
        wb_best = competitors_by_article(db, now=now)
    except Exception:
        wb_best = {}
    competitor_min: dict[str, tuple[float, str, str, int]] = {}
    own_urls: dict[str, str] = {}
    own_qty: dict[str, int] = {}
    browser_sites: dict[str, tuple[float, datetime, str]] = {}
    active_competitor_ids: set[tuple[str, str]] = set()
    try:
        from .browser_prices import cards
        from .competitor_visibility import ozon_selections
        active_competitor_ids = {
            (str(article), str(card["product_id"]))
            for article, selection in ozon_selections(db).items()
            for card in selection.active
        }
        for card in cards(db):
            if card["role"] == "own":
                own_urls.setdefault(card["article"], str(card["url"] or ""))
                own_qty.setdefault(card["article"], int(card["pack_qty"] or 1))
                if card["card_kopecks"] is not None and card["checked_at"]:
                    try:
                        checked = datetime.fromisoformat(card["checked_at"])
                        if checked.tzinfo is not None:
                            current = browser_sites.get(card["article"])
                            if current is None or checked > current[1]:
                                browser_sites[card["article"]] = (
                                    float(card["card_kopecks"]) / 100, checked, card["checked_at"],
                                )
                    except (TypeError, ValueError):
                        pass
                continue
            if (card["role"] != "competitor" or card["card_kopecks"] is None
                    or (str(card["article"]), str(card["product_id"])) not in active_competitor_ids):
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
        browser_sites = {}
    ceilings: dict[str, float] = {}
    site_prices: dict[str, tuple[float, datetime, str]] = {}
    site_first_seen: dict[str, datetime] = {}
    seller_checked: dict[str, datetime] = {}
    if client_id:
        # Актуальные наши цены Ozon (Seller API), а не исторические значения
        # отчётов: пользователь меняет цену в кабинете и обновляет её здесь.
        from .price_monitor_storage import latest_prices
        for row in latest_prices(db, str(client_id)):
            if row["kind"] == "seller":
                ceilings[row["article"]] = float(row["price_kopecks"]) / 100
                seller_checked[row["article"]] = datetime.fromisoformat(row["observed_at"])
            elif row["kind"] == "site":
                site_prices[row["article"]] = (
                    float(row["price_kopecks"]) / 100,
                    datetime.fromisoformat(row["confirmed_at"]), row["confirmed_at"],
                )
                site_first_seen[row["article"]] = datetime.fromisoformat(row["observed_at"])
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
        wb_winner = wb_best.get(article)
        own_pack = own_qty.get(article)
        api_site = site_prices.get(article)
        browser_site = browser_sites.get(article)
        # An unchanged report value can be repeated after a seller update while
        # Ozon is still publishing the new public price. Its confirmation time
        # alone does not prove that the old amount reflects the new seller price.
        seller_since = seller_checked.get(article)
        api_current = bool(api_site and (seller_since is None or site_first_seen[article] >= seller_since))
        browser_current = bool(browser_site and seller_since and browser_site[1] >= seller_since)
        selected = api_site if api_current else None
        source = "Ozon API" if api_current else None
        if browser_current and (selected is None or browser_site[1] > selected[1]):
            selected, source = browser_site, "Chrome"
        stale = selected is None and bool(api_site or browser_site)
        site = selected[0] if selected else None
        # Жёлтый сигнал — конкурент дешевле нашей фактической публичной
        # цены на сайте, а не предельной цены продавца/проектной НПЦ.
        lower = bool(winner is not None and site is not None
                     and winner[0] < float(site) / (own_pack or 1))
        site_change_unconfirmed = bool(
            source == "Chrome" and api_site and seller_since
            and site_first_seen[article] < seller_since and browser_site[0] == api_site[0]
        )
        last_check = selected or max((s for s in (api_site, browser_site) if s),
                                     key=lambda s: s[1], default=None)
        expected_site = (float(value) * site / float(ceiling)
                         if value is not None and site is not None and ceiling else None)
        # Рекомендация для предельной цены продавца: сначала целевая цена сайта
        # на 1 ₽ ниже конкурента за штуку, затем пересчёт через текущее
        # отношение предельная/сайт, чтобы учесть скидку Ozon.
        dumping_raw = ((winner[0] - 1.0) * (own_pack or 1) * float(ceiling) / site
                       if winner is not None and winner[0] > 1.0
                       and ceiling is not None and site is not None and ceiling > 0 and site > 0
                       else None)
        dumping = float(round_dumping_to_rubles(dumping_raw)) if dumping_raw is not None else None
        rows.append(LadderRow(
            article, name, category, volume_of(name, article), ceiling, edited, value,
            winner[0] if winner else None, False, "",
            competitor_name=winner[1] if winner else None,
            competitor_url=winner[2] if winner else None,
            wb_min=wb_winner[0] if wb_winner else None,
            wb_name=wb_winner[1] if wb_winner else None,
            wb_url=wb_winner[2] if wb_winner else None,
            own_url=own_urls.get(article) or None,
            pack_qty=winner[3] if winner else None,
            site_price=site,
            own_pack_qty=own_pack,
            competitor_lower=lower,
            expected_site_price=expected_site,
            dumping_price=dumping,
            dumping_market_price=dumping,
            site_price_stale=stale,
            site_price_source=source if not stale else None,
            site_checked_at=last_check[2] if last_check else None,
            site_change_unconfirmed=site_change_unconfirmed,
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
            problem = "; ".join(unique) if unique else ("нет предельной цены" if row.value is None else "в лестнице")
            dumping = row.dumping_price
            note = ""
            if dumping is not None:
                previous_value = seq[i-1].value if i > 0 else None
                next_value = seq[i+1].value if i+1 < len(seq) else None
                limited = False
                if next_value is not None and dumping >= next_value:
                    # Наибольшее целое число, строго меньшее следующей ступени.
                    dumping = float(ceil(next_value) - 1)
                    limited = True
                if dumping <= 0 or (previous_value is not None and dumping <= previous_value):
                    note = "нет допустимой цены по лестнице"
                    dumping = None
                elif limited:
                    note = (f"ограничен лестницей: рынок {row.dumping_market_price:.0f} "
                            f"→ итог {dumping:.0f} ₽")
                else:
                    note = "без ограничений лестницы"
            result.append(LadderRow(
                row.article, row.name, row.category, row.volume, row.ceiling, row.edited, row.value,
                row.competitor_min, bool(unique),
                problem,
                competitor_name=row.competitor_name, competitor_url=row.competitor_url,
                wb_min=row.wb_min, wb_name=row.wb_name, wb_url=row.wb_url,
                own_url=row.own_url,
                pack_qty=row.pack_qty,
                site_price=row.site_price,
                own_pack_qty=row.own_pack_qty,
                competitor_lower=row.competitor_lower,
                expected_site_price=row.expected_site_price,
                dumping_price=dumping,
                dumping_market_price=row.dumping_market_price,
                dumping_note=note,
                site_price_stale=row.site_price_stale,
                site_price_source=row.site_price_source,
                site_checked_at=row.site_checked_at,
                site_change_unconfirmed=row.site_change_unconfirmed,
            ))
    return result

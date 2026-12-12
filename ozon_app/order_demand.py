"""Daily demand from the local FBO/FBS order register, independent of financial reports."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .order_files import SCHEMES, status_group
from .seller_reports import _MOSCOW, ozon_today

ORDER_LABEL = "Заказано, шт."
_DAY = timedelta(days=1)


def order_account(db, preferred):
    if preferred:
        return preferred
    with db.read() as con:
        clients = con.execute("SELECT client FROM ozon_order_lines UNION SELECT client FROM ozon_order_days LIMIT 2").fetchall()
    return clients[0][0] if len(clients) == 1 else None


@dataclass
class Counts:
    parts: dict = field(default_factory=lambda: defaultdict(int))
    numbers: set = field(default_factory=set)
    missing_number: bool = False

    def add(self, other):
        for status, qty in other.parts.items():
            self.parts[status] += qty
        self.numbers.update(other.numbers)
        self.missing_number |= other.missing_number


@dataclass(frozen=True)
class DemandDay:
    day: date
    units: int | None
    orders: int | None
    delivered: int | None
    cancelled: int | None
    open: int | None
    complete: bool
    coverage: str


class OrderDemand:
    def __init__(self, account):
        self.account = account
        self.checked = defaultdict(dict)
        self.by_article = defaultdict(dict)
        self.uncertain = defaultdict(set)
        self.names = {}

    @classmethod
    def read(cls, db, preferred):
        record = cls(order_account(db, preferred))
        if not record.account:
            return record
        with db.read() as con:
            for day, scheme, checked in con.execute(
                    "SELECT day,scheme,checked_on FROM ozon_order_days WHERE client=?", (record.account,)):
                record.checked[date.fromisoformat(day)][scheme] = checked
            rows = con.execute("""SELECT article, lo, hi, number, status, SUM(qty)
                FROM ozon_order_lines WHERE client=? GROUP BY article,lo,hi,number,status""", (record.account,))
            for article, lo, hi, number, status, qty in rows:
                key = article.casefold()
                record.names[key] = article
                day = date.fromisoformat(lo)
                if lo != hi:
                    # Undated timezone on a legacy CSV near midnight: count the position once,
                    # on its exported day, but neither possible day is safe to call final.
                    record.uncertain[key].update((day, date.fromisoformat(hi)))
                group = record.by_article[key].setdefault(day, Counts())
                group.parts[status_group(status)] += qty
                if number:
                    group.numbers.add(number)
                else:
                    group.missing_number = True
        return record

    def products(self, db, other):
        result = dict(other)
        known = {a.casefold() for a in result}
        catalog = {p.article.casefold(): p for p in db.product_map().values()}
        for key, article in self.names.items():
            product = catalog.get(key)
            if key not in known and (not product or product.active):
                result[product.article if product else article] = product.name if product else article
        return result

    def years(self):
        return {day.year for day in self.checked} | {d.year for days in self.by_article.values() for d in days}

    def days(self, articles, years=None, today=None):
        keys = {a.casefold() for a in articles}
        if not keys:
            return []
        totals = defaultdict(Counts)
        uncertain = set()
        for key in keys:
            for day, counts in self.by_article.get(key, {}).items():
                totals[day].add(counts)
            uncertain.update(self.uncertain.get(key, ()))
        dates = self.checked.keys() | totals.keys() | uncertain
        if not dates:
            return []
        today = today or ozon_today()
        days = []
        first, last = min(dates), min(max(dates), today)
        for offset in range((last-first).days + 1):
            day = first + _DAY * offset
            if years is not None and day.year not in years:
                continue
            checks = self.checked.get(day, {})
            closed = {s for s in SCHEMES if (checks.get(s) or "") > day.isoformat()}
            received = {s for s in SCHEMES if checks.get(s)}
            counts = totals.get(day, Counts())
            qty = sum(counts.parts.values())
            complete = len(closed) == len(SCHEMES) and day not in uncertain and day < today
            known = bool(qty) or (len(received) == len(SCHEMES) and day not in uncertain)
            if day in uncertain:
                label = "Дата у границы суток: по CSV"
            elif complete:
                label = "FBO и FBS проверены"
            elif day == today and len(received) == len(SCHEMES):
                label = "Сегодня, на момент проверки"
            elif len(received) == len(SCHEMES):
                label = "Нет проверки после окончания дня"
            elif received:
                missing = "FBS" if SCHEMES[0] in received else "FBO"
                label = f"Нет проверки {missing}"
            elif qty:
                label = "По CSV, полнота не проверена"
            else:
                label = "Нет данных"
            days.append(DemandDay(day, qty if known else None,
                                  len(counts.numbers) if known and not counts.missing_number else None,
                                  *(counts.parts[k] if known else None for k in ("delivered","cancelled","open")),
                                  complete, label))
        return days


def market_day(day, end=False):
    return datetime.combine(day, time.max if end else time.min, _MOSCOW)

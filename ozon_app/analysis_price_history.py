"""Dated price checks for the report chart; never write a check into a financial calculation."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from itertools import groupby

from .ceiling_price_timeline import PriceCheck
from .price_monitor_storage import analysis_checks
from .seller_prices import SELLER_PRICE, SITE_PRICE


def day_end(day):
    return datetime.combine(day, time.max).astimezone()


def date_range(run):
    if not run.period_start or not run.period_end:
        return None, None
    return date.fromisoformat(run.period_start), date.fromisoformat(run.period_end)


def checked_text(stamps):
    dates = [dt.strftime("%d.%m.%Y %H:%M:%S") for dt in sorted(set(stamps))]
    if not dates:
        return ""
    return dates[0] if len(dates) == 1 else f"{dates[0]} – {dates[-1]}"


@dataclass(frozen=True)
class JournalEntry:
    at: datetime
    seller: PriceCheck | None
    site: PriceCheck | None
    last_seller_change: datetime | None
    changed: bool


class SellerJournal:
    def __init__(self, records=()):
        by_article = defaultdict(list)
        self.names = {}
        self.first = None
        for row in records:
            article = row["article"]
            key = article.casefold()
            self.names[key] = article
            at = datetime.fromisoformat(row["stamp"]).astimezone()
            by_article[key].append((at, row["id"], row["kind"], row["price_kopecks"]))
            if self.first is None or at < self.first:
                self.first = at
        self.entries, self.dates = {}, {}
        for key, checks in by_article.items():
            events, current, last_change = [], {}, None
            for at, simultaneous in groupby(sorted(checks), key=lambda c: c[0]):
                changed = False
                for _, _, kind, price in simultaneous:
                    if kind not in current or price != current[kind].price:
                        changed = True
                        if kind == SELLER_PRICE:
                            last_change = at
                    current[kind] = PriceCheck(price, at)
                events.append(JournalEntry(at, current.get(SELLER_PRICE), current.get(SITE_PRICE), last_change, changed))
            self.entries[key] = events
            self.dates[key] = [event.at for event in events]

    def at(self, article, cutoff):
        key = article.casefold()
        index = bisect_right(self.dates.get(key, ()), cutoff) - 1
        return self.entries[key][index] if index >= 0 else None

    def visible_events(self, article, years=None):
        events = [event for event in self.entries.get(article.casefold(), ())
                  if years is None or event.at.year in years]
        # Every change is shown at its true time, plus the last actual check of each day.
        for _, daily in groupby(events, key=lambda e: e.at.date()):
            day = list(daily)
            last = {c.checked_at for c in (day[-1].seller, day[-1].site) if c}
            yield from (e for e in day if e.changed or e.at in last)


class AnalysisPrices:
    def __init__(self, active, owners, journals, today=None):
        self.active = active
        self.owners = owners
        self.journals = journals
        self.today = today

    @classmethod
    def read(cls, db, active):
        owners = db.api_accounts_by_run()
        clients = set(owners.values()) | ({active} if active else set())
        return cls(active, owners, {client: SellerJournal(analysis_checks(db, client)) for client in clients})

    def account(self, run):
        if run.id in self.owners:
            return self.owners[run.id]
        # An imported Excel report does not identify the shop. If another monitored
        # account also covers this time, keep the archive separate from live prices.
        if run.period_end and any(client != self.active and book.first and
                                  book.first.date().isoformat() <= run.period_end
                                  for client, book in self.journals.items()):
            return None
        return self.active

    def resolve(self, run, article):
        """Return (use monitored source, last actual check <= report end, crossed a seller change)."""
        start, end = date_range(run)
        account = self.account(run)
        book = self.journals.get(account)
        if end is None:
            return False, None, False
        current = start <= (self.today or date.today()) <= end
        if not account:
            return current, None, False
        at = day_end(end)
        event = book.at(article, at) if book else None
        # A current period with Ozon connected must never substitute a price from a sale
        # when Ozon did not provide a seller price. Historical pre-monitoring data stay intact.
        monitored = bool(event or current)
        changed = bool(event and event.last_seller_change and event.last_seller_change.date() >= start)
        return monitored, event, changed

    def products(self, db):
        existing = db.historical_products(exclude_archived=True)
        known = {a.casefold() for a in existing}
        catalog = {p.article.casefold(): p for p in db.product_map().values()}
        book = self.journals.get(self.active)
        if book:
            for key, article in book.names.items():
                product = catalog.get(key)
                if key not in known and (product is None or product.active):
                    existing[product.article if product else article] = product.name if product else article
                    known.add(key)
        return existing

    def years(self):
        return {e.at.year for book in self.journals.values() for rows in book.entries.values() for e in rows}

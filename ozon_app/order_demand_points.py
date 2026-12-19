"""Present the order day and independent price observations on one time axis."""
from datetime import timedelta
from itertools import groupby

from .analysis_price_history import checked_text
from .order_demand import market_day
from .seller_reports import _MOSCOW
from .price_analysis import PriceAnalysisPoint


def demand_points(days, history, account, article):
    book = history.journals.get(account) if history and article else None
    table, chart = [], []

    def make(at, event, *, day=None, seller_marker=False, site_marker=False):
        seller = event.seller if event else None
        site = event.site if event else None
        return PriceAnalysisPoint(
            None, day.day.strftime("%d.%m.%Y") if day else at.astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M:%S"),
            None, None, None, None, seller.price / 100 if seller else None, site.price / 100 if site else None,
            "Ozon" if event else "", checked_text([seller.checked_at]) if seller else "",
            checked_text([site.checked_at]) if site else "", at.astimezone(_MOSCOW), account=account, monitored=True, comparable=False,
            seller_marker=seller_marker, site_marker=site_marker, demand=day)

    for _, segment in groupby(enumerate(days), lambda e: e[1].day.toordinal() - e[0]):
        segment = [day for _, day in segment]
        first, end = market_day(segment[0].day), market_day(segment[-1].day, True)
        if book:
            earlier = book.at(article, first - timedelta(microseconds=1))
            if earlier:
                chart.append(make(first, earlier, seller_marker=bool(earlier.seller), site_marker=bool(earlier.site)))
            for event in book.visible_events(article):
                if first <= event.at <= end:
                    chart.append(make(event.at, event, seller_marker=bool(event.seller and event.seller.checked_at == event.at),
                                      site_marker=bool(event.site and event.site.checked_at == event.at)))
        for day in segment:
            at = market_day(day.day, True)
            event = book.at(article, at) if book else None
            point = make(at, event, day=day, seller_marker=bool(day.day == segment[-1].day and event and event.seller),
                         site_marker=bool(day.day == segment[-1].day and event and event.site))
            table.append(point)
            chart.append(point)
    return table, sorted(chart, key=lambda p: p.at)

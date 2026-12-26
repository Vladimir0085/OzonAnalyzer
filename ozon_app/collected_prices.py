"""A read-only view of collected prices from both marketplaces."""
from collections import defaultdict
from datetime import datetime, timezone

from . import browser_prices, wb_prices


def _checked_at(row):
    try:
        return datetime.fromisoformat(row['checked_at']).astimezone(timezone.utc)
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def observations(db, *, now=None):
    now = now or datetime.now(timezone.utc)
    rows = [
        dict(row, platform='Ozon', source='Ozon Price Monitor', payment='С банками / другие банки',
             freshness='', region='Москва')
        for row in browser_prices.collected_prices(db)
    ]

    mappings = defaultdict(list)
    for card in wb_prices.cards(db):
        mappings[card['nm_id']].append(card)
    with db.read() as con:
        wb_observations = con.execute(wb_prices.PRICE_WITH_STOCK + ' ORDER BY p.id DESC').fetchall()
    for observation in wb_observations:
        nm_id = observation['nm_id']
        links = mappings[nm_id]
        quantities = {link['pack_qty'] for link in links}
        article = ' · '.join(
            f"{link['article']} ×{link['pack_qty']}" if len(quantities) > 1 else link['article']
            for link in links
        )
        own_name = ' · '.join(dict.fromkeys(link['our_product_name'] for link in links if link['our_product_name']))
        name = ' · '.join(dict.fromkeys(link['name'] for link in links if link['name']))
        comment = observation['comment']
        title = comment.removeprefix('Карточка WB: ') if comment.startswith('Карточка WB: ') else name
        rows.append(dict(
            platform='WB', product_id=nm_id, checked_at=observation['checked_at'],
            card_kopecks=observation['price_kopecks'], regular_kopecks=observation['regular_kopecks'],
            role='competitor' if links else None, article=article, our_product_name=own_name,
            pack_qty=next(iter(quantities)) if len(quantities) == 1 else None,
            title=title or f'WB {nm_id}', name=name, source=observation['source'],
            payment=observation['payment'], region=observation['region'],
            freshness=('Нет в наличии' if wb_prices.is_out_of_stock(observation) else
                       'Актуальна' if wb_prices.price_is_current(observation, now) else 'Устарела'),
        ))
    return sorted(rows, key=_checked_at, reverse=True)

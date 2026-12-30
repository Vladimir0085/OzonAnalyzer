from __future__ import annotations

import sqlite3
from datetime import datetime

from .database import Database
from .marketplace_journal import OZON_API, outcome, record, rub
from .seller_prices import SELLER_PRICE, SITE_PRICE, PriceSnapshot


_LATEST = """
    SELECT p.* FROM ozon_price_observations AS p
    JOIN (
        SELECT MAX(id) AS id FROM ozon_price_observations
        WHERE client_id = ? GROUP BY article, kind
    ) AS latest ON latest.id = p.id
"""


def save_snapshots(db: Database, client_id: str, snapshots: tuple[PriceSnapshot, ...]) -> tuple[int, int]:
    added = changed = 0
    accepted = {}
    with db.transaction() as connection:
        latest = {(row["article"], row["kind"]): (row["id"], row["price_kopecks"], row["confirmed_at"])
                  for row in connection.execute(_LATEST, (client_id,))}
        for snapshot in snapshots:
            checked_at = datetime.fromisoformat(snapshot.observed_at).astimezone()
            for article, price in snapshot.prices.items():
                previous = latest.get((article, snapshot.kind))
                if previous is not None and checked_at < datetime.fromisoformat(previous[2]).astimezone():
                    continue
                old = previous[1] if previous is not None else None
                if snapshot.kind == SELLER_PRICE:
                    accepted[article] = (price, snapshot.observed_at)
                if old == price:
                    if previous[2] == snapshot.observed_at:
                        continue
                    # Preserve the previous real confirmation before advancing it, including
                    # the last one saved by older versions. Never invent checks for intervening days.
                    connection.execute("""INSERT OR IGNORE INTO ozon_price_confirmations
                        SELECT id, confirmed_at FROM ozon_price_observations WHERE id=? AND confirmed_at<>observed_at""",
                        (previous[0],))
                    connection.execute(
                        "UPDATE ozon_price_observations SET confirmed_at = ? WHERE id = ?",
                        (snapshot.observed_at, previous[0]),
                    )
                    latest[(article, snapshot.kind)] = (previous[0], price, snapshot.observed_at)
                    continue
                new_id = connection.execute(
                    """INSERT INTO ozon_price_observations
                    (client_id, article, kind, price_kopecks, previous_kopecks, observed_at, confirmed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (client_id, article, snapshot.kind, price, old, snapshot.observed_at, snapshot.observed_at),
                ).lastrowid
                latest[(article, snapshot.kind)] = (new_id, price, snapshot.observed_at)
                added += old is None
                changed += old is not None
        if accepted:
            from .profit_forecast import archive_safely
            archive_safely(connection, str(client_id), accepted)
    return added, changed


def latest_prices(db: Database, client_id: str) -> list[sqlite3.Row]:
    with db.read() as connection:
        return connection.execute(_LATEST + " ORDER BY p.article, p.kind", (client_id,)).fetchall()


def unconfirmed_site_articles(db: Database, client_id: str, articles) -> list[str]:
    """Seller prices whose public amount has not changed/appeared since the seller update."""
    latest = {(row["article"], row["kind"]): row for row in latest_prices(db, client_id)}
    unconfirmed = []
    for article in articles:
        seller = latest.get((article, "seller"))
        site = latest.get((article, "site"))
        if seller and (site is None or datetime.fromisoformat(site["observed_at"])
                       < datetime.fromisoformat(seller["observed_at"])):
            unconfirmed.append(article)
    return unconfirmed


def journal_price_result(db, client_id, result=None, *, error="", status="failed"):
    """Describe requested public prices and seller prices independently."""
    operations = {SELLER_PRICE: "Получение цен продавца", SITE_PRICE: "Получение цен на сайте"}
    if result is None:
        for operation in operations.values():
            record(db, OZON_API, operation, status, error)
        return
    try:
        latest = latest_prices(db, client_id)
    except sqlite3.Error:
        for operation in operations.values():
            record(db, OZON_API, operation, "failed", "Не удалось сверить сохранённые цены с ответом API.")
        return
    known = {kind: {row["article"]: row for row in latest if row["kind"] == kind} for kind in operations}
    received = {snapshot.kind: snapshot.prices for snapshot in result.snapshots}
    for kind, operation in operations.items():
        prices = received.get(kind, {})
        expected = set(known[kind]) | set(prices)
        reason = "API не вернул цену в рублях по артикулу."
        if kind == SITE_PRICE:
            expected.update(received.get(SELLER_PRICE, {}))
            reason = (result.site_error or ("Запрос отчёта пропущен: API не вернул цен продавца."
                      if kind not in received else "В товарном отчёте нет публичной цены в рублях."))
        missing = expected - prices.keys()
        stale = set()
        if kind == SITE_PRICE:
            for article in prices:
                seller = known[SELLER_PRICE].get(article)
                site = known[SITE_PRICE].get(article)
                if seller and site and datetime.fromisoformat(site["observed_at"]) < datetime.fromisoformat(seller["observed_at"]):
                    stale.add(article)
        details = [f"{article}: {rub(price)}." +
                   (" Отчёт ещё не подтвердил обновление после изменения цены продавца." if article in stale else "")
                   for article, price in sorted(prices.items())]
        details.extend(f"{article}: {reason}" for article in sorted(missing))
        state = outcome(len(prices) - len(stale), len(expected))
        if not prices and kind not in received:
            state = "failed" if result.site_error else "skipped"
        elif stale and state == "failed":
            state = "unknown"
        summary = f"Подтверждено: {len(prices) - len(stale)}. Не получено по известным артикулам: {len(missing)}."
        if stale:
            summary += f" Обновление цены не подтверждено: {len(stale)}."
        if not prices:
            summary += " " + reason
        record(db, OZON_API, operation, state, summary, details)


def price_events(db: Database, client_id: str, article: str = "") -> list[sqlite3.Row]:
    match = " AND article = ?" if article else ""
    params = (client_id, article) if article else (client_id,)
    with db.read() as connection:
        return connection.execute(
            "SELECT * FROM ozon_price_observations WHERE client_id = ?" + match + " ORDER BY id DESC LIMIT 500",
            params,
        ).fetchall()


def timeline_observations(db: Database, client_id: str) -> list[sqlite3.Row]:
    with db.read() as connection:
        return connection.execute(
            "SELECT * FROM ozon_price_observations WHERE client_id = ? ORDER BY id", (client_id,),
        ).fetchall()


def last_price_account(db: Database) -> str | None:
    """Show the last monitored account even when the saved key is absent."""
    with db.read() as connection:
        row = connection.execute("SELECT client_id FROM ozon_price_observations ORDER BY id DESC LIMIT 1").fetchone()
    return row["client_id"] if row else None


def analysis_checks(db: Database, client_id: str):
    """Return actual changes and confirmations, scoped to a single seller account."""
    with db.read() as con:
        return con.execute("""
            SELECT article,kind,price_kopecks,observed_at AS stamp,id FROM ozon_price_observations WHERE client_id=?
            UNION
            SELECT article,kind,price_kopecks,confirmed_at,id FROM ozon_price_observations WHERE client_id=?
            UNION
            SELECT p.article,p.kind,p.price_kopecks,c.checked_at,p.id
              FROM ozon_price_confirmations c JOIN ozon_price_observations p ON p.id=c.observation_id
              WHERE p.client_id=?
            ORDER BY stamp,id""", (client_id, client_id, client_id)).fetchall()

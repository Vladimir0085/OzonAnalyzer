from __future__ import annotations

import sqlite3

from .database import Database
from .seller_prices import PriceSnapshot


_LATEST = """
    SELECT p.* FROM ozon_price_observations AS p
    JOIN (
        SELECT MAX(id) AS id FROM ozon_price_observations
        WHERE client_id = ? GROUP BY article, kind
    ) AS latest ON latest.id = p.id
"""


def save_snapshots(db: Database, client_id: str, snapshots: tuple[PriceSnapshot, ...]) -> tuple[int, int]:
    added = changed = 0
    with db.transaction() as connection:
        latest = {(row["article"], row["kind"]): row for row in connection.execute(_LATEST, (client_id,))}
        for snapshot in snapshots:
            for article, price in snapshot.prices.items():
                previous = latest.get((article, snapshot.kind))
                if previous is not None and snapshot.observed_at < previous["confirmed_at"]:
                    continue
                old = previous["price_kopecks"] if previous is not None else None
                if old == price:
                    connection.execute(
                        "UPDATE ozon_price_observations SET confirmed_at = ? WHERE id = ?",
                        (snapshot.observed_at, previous["id"]),
                    )
                    continue
                new_id = connection.execute(
                    """INSERT INTO ozon_price_observations
                    (client_id, article, kind, price_kopecks, previous_kopecks, observed_at, confirmed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (client_id, article, snapshot.kind, price, old, snapshot.observed_at, snapshot.observed_at),
                ).lastrowid
                latest[(article, snapshot.kind)] = connection.execute(
                    "SELECT * FROM ozon_price_observations WHERE id = ?", (new_id,),
                ).fetchone()
                added += old is None
                changed += old is not None
    return added, changed


def latest_prices(db: Database, client_id: str) -> list[sqlite3.Row]:
    with db.read() as connection:
        return connection.execute(_LATEST + " ORDER BY p.article, p.kind", (client_id,)).fetchall()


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

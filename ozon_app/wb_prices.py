"""Wildberries: самостоятельные привязки карточек конкурентов (без Ozon-таблиц).

Первый этап P1.1: хранение ссылок и упаковки. Подтверждённые цены WB будет
добавлять следующий этап в отдельные wb_price_observations; до этого момента
цены/победитель WB в лестнице не выдумываются.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit


SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_price_cards (
    article TEXT NOT NULL,
    nm_id TEXT NOT NULL,
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    pack_qty INTEGER NOT NULL CHECK(pack_qty BETWEEN 1 AND 10000),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(article, nm_id)
);
CREATE INDEX IF NOT EXISTS ix_wb_price_cards_nm ON wb_price_cards(nm_id);
"""

WB_HOSTS = ("wildberries.ru", "www.wildberries.ru")


def card_url(value: object) -> tuple[str, str]:
    """Вернуть (nm_id, каноническая ссылка) полной карточки WB."""
    try:
        raw = str(value).strip()
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        match = re.fullmatch(r"/catalog/(\d{5,15})/detail\.aspx/?", parsed.path, re.IGNORECASE)
        if (parsed.scheme != "https" or host not in WB_HOSTS or parsed.username or parsed.password
                or parsed.port not in (None, 443) or not match):
            raise ValueError
        nm_id = match[1]
        return nm_id, f"https://www.wildberries.ru/catalog/{nm_id}/detail.aspx"
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Нужна полная ссылка на карточку Wildberries вида https://www.wildberries.ru/catalog/123456789/detail.aspx.") from None


def save_card(db, article: str, url: object, name: str, pack_qty: int) -> str:
    """Добавить/обновить WB-конкурента для активного нашего артикула."""
    article, name = str(article).strip(), str(name).strip()
    nm_id, canonical = card_url(url)
    name = name or f"WB {nm_id}"
    if not article or len(article) > 200 or len(name) > 200:
        raise ValueError("Укажите наш артикул; название карточки WB — до 200 символов.")
    if type(pack_qty) is not int or not 1 <= pack_qty <= 10000:
        raise ValueError("Количество в упаковке: от 1 до 10000.")
    with db.transaction() as con:
        if not con.execute("SELECT 1 FROM products WHERE article=? AND active=1", (article,)).fetchone():
            raise ValueError("Выберите активный артикул из справочника товаров.")
        con.execute(
            """INSERT INTO wb_price_cards(article,nm_id,url,name,pack_qty,updated_at)
               VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(article,nm_id) DO UPDATE SET
                 url=excluded.url,name=excluded.name,pack_qty=excluded.pack_qty,
                 updated_at=CURRENT_TIMESTAMP""",
            (article, nm_id, canonical, name, pack_qty),
        )
    return nm_id


def delete_card(db, article: str, nm_id: str) -> None:
    with db.transaction() as con:
        con.execute("DELETE FROM wb_price_cards WHERE article=? AND nm_id=?", (article, str(nm_id)))


def cards(db) -> list:
    """WB-ссылки вместе с нашим названием/категорией/архивностью для UI."""
    with db.read() as con:
        return con.execute(
            """SELECT c.*, p.name AS our_product_name, p.category AS our_category,
                      p.active AS active
               FROM wb_price_cards AS c LEFT JOIN products AS p ON p.article=c.article
               ORDER BY c.article COLLATE NOCASE, c.name COLLATE NOCASE, c.nm_id"""
        ).fetchall()

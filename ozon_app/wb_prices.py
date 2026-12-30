"""Wildberries: карточки и история наблюдений отдельно от данных Ozon."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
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
CREATE TABLE IF NOT EXISTS wb_price_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nm_id TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    price_kopecks INTEGER NOT NULL CHECK(price_kopecks > 0),
    regular_kopecks INTEGER CHECK(regular_kopecks IS NULL OR regular_kopecks > 0),
    region TEXT NOT NULL DEFAULT 'Москва',
    payment TEXT NOT NULL DEFAULT 'не указано',
    source TEXT NOT NULL DEFAULT 'manual',
    comment TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_wb_price_obs_nm ON wb_price_observations(nm_id,checked_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS wb_out_of_stock (
    nm_id TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL
);
"""

WB_HOSTS = ("wildberries.ru", "www.wildberries.ru")
CURRENT_PRICE_MAX_AGE = timedelta(hours=24)


def price_is_current(observation, now: datetime | None = None) -> bool:
    """Only a recent, time-stamped WB observation can represent a current price."""
    if observation is None or is_out_of_stock(observation):
        return False
    try:
        checked = datetime.fromisoformat(str(observation["checked_at"]))
        if checked.tzinfo is None:
            return False
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must include a timezone")
        age = current - checked
        return timedelta(0) <= age <= CURRENT_PRICE_MAX_AGE
    except (TypeError, ValueError, KeyError):
        return False


def is_out_of_stock(observation) -> bool:
    return bool(observation is not None and "unavailable_at" in observation.keys() and observation["unavailable_at"])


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


def fill_placeholder_name(db, nm_id: str, observed_name: str) -> int:
    """Заполнить имя WB-карточки после проверки, не меняя названия пользователя.

    Пустое имя при добавлении превращается в заглушку ``WB <nm_id>``. После
    успешного чтения карточки заменяем только такую заглушку (у всех привязок
    этого nm_id). Явно заданное пользователем имя сохраняется.
    """
    nm_id, title = str(nm_id).strip(), str(observed_name or "").strip()[:200]
    if not title:
        return 0
    with db.transaction() as con:
        changed = con.execute(
            "UPDATE wb_price_cards SET name=?,updated_at=CURRENT_TIMESTAMP "
            "WHERE nm_id=? AND (trim(name)='' OR name=?)",
            (title, nm_id, f"WB {nm_id}"),
        ).rowcount
    return int(changed or 0)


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


def record_price(
    db, nm_id: str, price_kopecks: int, *, regular_kopecks: int | None = None,
    checked_at: str | None = None, region: str = "Москва", payment: str = "не указано",
    source: str = "manual", comment: str = "",
) -> None:
    """Добавить наблюдение цены WB за упаковку с указанным источником."""
    nm_id = str(nm_id).strip()
    if type(price_kopecks) is not int or not 0 < price_kopecks <= 100_000_000_00:
        raise ValueError("Цена WB должна быть положительной суммой в копейках.")
    if regular_kopecks is not None and (type(regular_kopecks) is not int or regular_kopecks <= 0):
        raise ValueError("Обычная цена WB должна быть положительной суммой в копейках.")
    checked = checked_at or datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        if datetime.fromisoformat(checked).tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Некорректные дата и время проверки WB.") from None
    region = str(region).strip() or "Москва"
    payment = str(payment).strip() or "не указано"
    source = str(source).strip() or "manual"
    if any(len(value) > 200 for value in (region, payment, source, comment)):
        raise ValueError("Слишком длинное описание условия или источника цены WB.")
    with db.transaction() as con:
        if not con.execute("SELECT 1 FROM wb_price_cards WHERE nm_id=? LIMIT 1", (nm_id,)).fetchone():
            raise ValueError("Сначала добавьте WB-ссылку этого товара в справочник.")
        con.execute(
            """INSERT INTO wb_price_observations
               (nm_id,checked_at,price_kopecks,regular_kopecks,region,payment,source,comment)
               VALUES(?,?,?,?,?,?,?,?)""",
            (nm_id, checked, price_kopecks, regular_kopecks, region, payment, source, comment),
        )


def record_unavailable(db, nm_id: str, checked_at: str | None = None) -> None:
    """Save a verified Moscow stock-out without creating a fake price."""
    checked = checked_at or datetime.now().astimezone().isoformat(timespec="seconds")
    if datetime.fromisoformat(checked).tzinfo is None:
        raise ValueError("Некорректные дата и время проверки WB.")
    with db.transaction() as con:
        if not con.execute("SELECT 1 FROM wb_price_cards WHERE nm_id=? LIMIT 1", (str(nm_id),)).fetchone():
            raise ValueError("Карточка WB больше не привязана к справочнику.")
        con.execute(
            """INSERT INTO wb_out_of_stock(nm_id,checked_at) VALUES(?,?)
               ON CONFLICT(nm_id) DO UPDATE SET checked_at=excluded.checked_at
               WHERE julianday(excluded.checked_at)>=julianday(wb_out_of_stock.checked_at)""",
            (str(nm_id), checked),
        )


PRICE_WITH_STOCK = """
    SELECT p.*, s.checked_at AS unavailable_at
    FROM wb_price_observations p LEFT JOIN wb_out_of_stock s
      ON s.nm_id=p.nm_id AND p.region='Москва' AND julianday(s.checked_at)>=julianday(p.checked_at)
"""


def latest_prices(db) -> dict[str, object]:
    """Последнее наблюдение по каждому WB ID (история хранится отдельно)."""
    with db.read() as con:
        rows = con.execute(PRICE_WITH_STOCK + " ORDER BY julianday(p.checked_at) DESC,p.id DESC").fetchall()
        no_price = con.execute("""
            SELECT s.nm_id, s.checked_at, s.checked_at AS unavailable_at, 'Москва' AS region,
                   'WB Кошелёк' AS payment, NULL AS price_kopecks, NULL AS regular_kopecks
            FROM wb_out_of_stock s
            WHERE NOT EXISTS (SELECT 1 FROM wb_price_observations p WHERE p.nm_id=s.nm_id)
        """).fetchall()
    latest = {}
    for row in [*rows, *no_price]:
        latest.setdefault(str(row["nm_id"]), row)
    return latest


def history(db, nm_id: str) -> list:
    with db.read() as con:
        return con.execute(
            "SELECT * FROM wb_price_observations WHERE nm_id=? ORDER BY julianday(checked_at) DESC,id DESC",
            (str(nm_id),),
        ).fetchall()


def competitors_by_article(db, *, now: datetime | None = None) -> dict[str, tuple[float, str, str, int]]:
    """Минимум свежей цены WB за штуку среди участвующих в отчёте.

    Если у нашего артикула есть действующее одиночное предложение WB, наборы
    из нескольких горшков скрыты, кроме вручную добавленных галочкой.
    """
    from .competitor_visibility import wb_selections

    latest = latest_prices(db)
    result: dict[str, tuple[float, str, str, int]] = {}
    for article, selection in wb_selections(db, now=now).items():
        for card in selection.active:
            obs = latest.get(str(card["nm_id"]))
            if not price_is_current(obs, now):
                continue
            qty = int(card["pack_qty"] or 1)
            unit = int(obs["price_kopecks"]) / 100 / qty
            current = result.get(article)
            if current is None or unit < current[0]:
                result[article] = (unit, str(card["name"]), str(card["url"]), qty)
    return result


def cards_for_collection(db, *, now: datetime | None = None) -> list:
    """Уникальные WB-карточки, которые нужно проверять при текущих настройках.

    По умолчанию скрытые наборы не собираются. Галочка «Получать цены скрытых
    конкурентов» возвращает их в очередь; вручную включённые в отчёт карточки
    считаются активными и собираются независимо от неё.
    """
    from .competitor_checks import hidden_prices_enabled

    if hidden_prices_enabled(db):
        return [card for card in cards(db) if card["active"]]
    from .competitor_visibility import wb_selections

    unique = {}
    for selection in wb_selections(db, now=now).values():
        for card in selection.active:
            unique.setdefault(str(card["nm_id"]), card)
    return list(unique.values())

"""Какие предложения конкурентов участвуют в текущем отчёте.

Правило простое и действует отдельно на площадку и наш артикул: если есть
одиночное предложение (pack_qty=1) с действующей подтверждённой ценой, то
многогоршковые предложения этого артикула на этой площадке автоматически
скрываются. Пользователь может вручную вернуть конкретный скрытый набор в
отчёт галочкой. Скрытие не удаляет ни привязку, ни историю наблюдений.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime


REPORT_INCLUDED_SETTING = "competitor_report_included_v1"
PLATFORMS = ("ozon", "wb")


def _key(platform: str, article: str, card_id: object) -> str:
    if platform not in PLATFORMS:
        raise ValueError("Неизвестная площадка.")
    return f"{platform}:{article}:{card_id}"


def parse_manual_included(raw: object) -> set[str]:
    """Разобрать сохранённые ключи ручного включения из JSON-строки."""
    try:
        value = json.loads(raw or "{}") if isinstance(raw, str) else raw
        if not isinstance(value, dict):
            return set()
        return {str(key) for key, included in value.items() if included is True or included == 1}
    except (TypeError, ValueError, json.JSONDecodeError):
        return set()


def manual_included(db) -> set[str]:
    """Ключи карточек, вручную добавленных в отчёт."""
    return parse_manual_included(db.get_setting(REPORT_INCLUDED_SETTING, "{}"))


def set_manual_included(db, platform: str, article: str, card_id: object, included: bool) -> None:
    """Сохранить ручное включение карточки; false удаляет только флажок."""
    key = _key(platform, str(article), card_id)
    raw = {}
    try:
        loaded = json.loads(db.get_setting(REPORT_INCLUDED_SETTING, "{}") or "{}")
        if isinstance(loaded, dict):
            raw = {str(k): v for k, v in loaded.items() if v is True or v == 1}
    except (TypeError, ValueError, json.JSONDecodeError):
        raw = {}
    if included:
        raw[key] = True
    else:
        raw.pop(key, None)
    db.set_setting(REPORT_INCLUDED_SETTING, json.dumps(raw, ensure_ascii=False, sort_keys=True))


def ozon_price_is_current(card) -> bool:
    """Последняя проверенная цена Ozon числовая и не помечена ошибкой."""
    try:
        state = card["check_state"]
        return card["card_kopecks"] is not None and state != "error"
    except (IndexError, KeyError, TypeError):
        return False


@dataclass(frozen=True, slots=True)
class CompetitorSelection:
    """Результат отбора для одного нашего артикула и одной площадки."""

    active: tuple
    hidden: tuple
    auto_hidden: tuple
    manually_included: tuple

    @property
    def hidden_count(self) -> int:
        return len(self.hidden)


def select_cards(cards, platform: str, article: str, included_keys: set[str], is_current) -> CompetitorSelection:
    """Разделить карточки одного артикула/площадки на отчёт и скрытые.

    ``cards`` — активные привязки конкурентов только этой площадки.
    ``is_current(card)`` сообщает, есть ли действующая подтверждённая цена.
    """
    rows = tuple(cards)
    id_field = "product_id" if platform == "ozon" else "nm_id"
    has_single = any(int(card["pack_qty"] or 1) == 1 and is_current(card) for card in rows)
    auto_hidden = tuple(card for card in rows if has_single and int(card["pack_qty"] or 1) != 1)
    active, hidden, manual = [], [], []
    for card in rows:
        if card in auto_hidden:
            key = _key(platform, str(article), card[id_field])
            if key in included_keys:
                active.append(card)
                manual.append(card)
            else:
                hidden.append(card)
        else:
            active.append(card)
    return CompetitorSelection(tuple(active), tuple(hidden), auto_hidden, tuple(manual))


def ozon_selections(db, *, included_keys: set[str] | None = None) -> dict[str, CompetitorSelection]:
    """Актуальные привязки конкурентов Ozon по нашим артикулам."""
    from . import browser_prices as prices

    included = manual_included(db) if included_keys is None else included_keys
    grouped: dict[str, list] = defaultdict(list)
    for card in prices.cards(db):
        if card["role"] == "competitor" and card["active"]:
            grouped[str(card["article"])].append(card)
    return {
        article: select_cards(cards, "ozon", article, included, ozon_price_is_current)
        for article, cards in grouped.items()
    }


def wb_selections(db, *, now: datetime | None = None, included_keys: set[str] | None = None) -> dict[str, CompetitorSelection]:
    """Актуальные привязки конкурентов WB по нашим артикулам."""
    from . import wb_prices as wb

    included = manual_included(db) if included_keys is None else included_keys
    latest = wb.latest_prices(db)
    grouped: dict[str, list] = defaultdict(list)
    for card in wb.cards(db):
        if card["active"]:
            grouped[str(card["article"])].append(card)
    return {
        article: select_cards(
            cards, "wb", article, included,
            lambda card, observation=latest: wb.price_is_current(observation.get(str(card["nm_id"])), now),
        )
        for article, cards in grouped.items()
    }

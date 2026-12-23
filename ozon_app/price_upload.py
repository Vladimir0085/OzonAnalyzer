"""Подготовка и выгрузка новых предельных цен проекта в Ozon Seller API (только по подтверждению)."""
from __future__ import annotations
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from math import isfinite

from .marketplace_journal import OZON_API, outcome, record
from .price_ladder import build_ladder

UPLOAD_OPERATION = "Выгрузка цен продавца"
MISSING_CONFIRMATION = "Ozon не вернул результат по артикулу"


@dataclass(frozen=True)
class PriceChange:
    article: str
    name: str
    old_price: float | None
    new_price: float
    expected_site: float | None = None
    warning: str = ""
    own_product_ids: tuple[str, ...] = ()


@dataclass
class UploadPlan:
    changes: list[PriceChange] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class UploadResult:
    updated: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def format_price(value: float | Decimal) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Некорректная новая цена.") from None
    if not number.is_finite() or number <= 0:
        raise ValueError("Новая цена должна быть положительным числом.")
    return str(number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def build_upload_plan(db, client_id: str | None) -> UploadPlan:
    """Только проектные НПЦ, отличающиеся от текущей предельной цены Ozon."""
    from .browser_prices import cards
    own: dict[str, list[str]] = {}
    for card in cards(db):
        if card["role"] == "own":
            own.setdefault(str(card["article"]), []).append(str(card["product_id"]))
    plan = UploadPlan()
    rows = build_ladder(db, client_id)
    for row in rows:
        if row.edited is None:
            continue
        if row.ceiling is not None and abs(row.edited - row.ceiling) < 0.005:
            continue  # уже установлено; повторно не отправляем
        ids = tuple(dict.fromkeys(own.get(row.article, ())))
        if not ids:
            plan.skipped.append((row.article, "не привязана наша карточка Ozon"))
            continue
        warning = row.problem if row.violation else ""
        plan.changes.append(PriceChange(
            row.article, row.name, row.ceiling, row.edited,
            row.expected_site_price, warning, ids,
        ))
    plan.warnings = [f"{r.article}: {r.problem}" for r in rows if r.violation]
    return plan


def payload_for(changes: list[PriceChange]) -> dict:
    """Минимальный payload: меняем только price, не old_price/min_price/акции."""
    if not changes:
        raise ValueError("Нет новых проектных цен для выгрузки в Ozon.")
    if len(changes) > 1000:
        raise ValueError("Ozon принимает не более 1000 цен за один запрос.")
    prices = []
    for change in changes:
        if not change.article or not change.article.strip():
            raise ValueError("Пустой артикул в выгрузке.")
        prices.append({
            "offer_id": change.article,
            "price": format_price(change.new_price),
            "currency_code": "RUB",
        })
    return {"prices": prices}


def send_price_changes(client, changes: list[PriceChange], *, journal_db=None, skipped=()) -> UploadResult:
    payload = payload_for(changes)
    lines = {change.article: (f"{change.article} · {change.name}: "
                              f"{change.old_price if change.old_price is not None else '—'} "
                              f"→ {format_price(change.new_price)} ₽")
             for change in changes}
    omitted = [f"{article}: пропущен. {reason}" for article, reason in skipped]
    if journal_db is not None:
        record(journal_db, OZON_API, UPLOAD_OPERATION, "started", f"К отправке: {len(changes)} артикулов.",
               [*lines.values(), *omitted])
    try:
        result = _send(client, payload, set(lines))
    except Exception as exc:
        if journal_db is not None:
            denied = "HTTP 403" in str(exc)
            summary = ("Ozon отклонил запрос: нет доступа." if denied else
                       "Результат не подтверждён. Сверьте цены в Ozon Seller перед повтором.")
            record(journal_db, OZON_API, UPLOAD_OPERATION, "failed" if denied else "unknown",
                   summary, [str(exc), *lines.values(), *omitted])
        raise
    if journal_db is not None:
        status = outcome(len(result.updated), len(lines))
        unknown = sum(reason == MISSING_CONFIRMATION for _, reason in result.failed)
        if unknown and not result.updated:
            status = "unknown"
        ok = [f"{lines[article]} — принято Ozon." for article in result.updated]
        failures = [f"{lines[article]} — {reason}." for article, reason in result.failed]
        record(journal_db, OZON_API, UPLOAD_OPERATION, status,
               f"Принято: {len(ok)}. Отклонено: {len(failures) - unknown}. Нет подтверждения: {unknown}.",
               [*ok, *failures, *omitted])
    return result


def _send(client, payload, known):
    try:
        response = client._post("/v1/product/import/prices", payload)
    except Exception as exc:
        text = str(exc)
        if "отказал в доступе" in text and "HTTP 403" not in text:
            raise type(exc)(
                "Ozon запретил обновление цен (HTTP 403). Проверьте, что API-ключ "
                "имеет право изменять цены товаров; ключ только для чтения не подойдёт. "
                "Цены не изменены."
            ) from None
        raise
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, list):
        raise ValueError("Ozon вернул неожиданный ответ на обновление цен. Проверьте фактические цены перед повтором.")
    confirmations = {}
    for item in result:
        if not isinstance(item, dict):
            continue
        article = str(item.get("offer_id") or "")
        if article not in known:
            continue
        errors = item.get("errors") or []
        if item.get("updated") is True and not errors:
            details = ""
        else:
            failures = []
            for err in errors if isinstance(errors, list) else [errors]:
                if isinstance(err, dict):
                    failures.append(str(err.get("message") or err.get("code") or "Ошибка Ozon")[:300])
                else:
                    failures.append(str(err)[:300])
            details = "; ".join(failures) or "Ozon не применил цену"
        if article in confirmations and confirmations[article] != details:
            confirmations[article] = MISSING_CONFIRMATION
        else:
            confirmations[article] = details
    out = UploadResult()
    for article in sorted(known):
        reason = confirmations.get(article, MISSING_CONFIRMATION)
        if reason:
            out.failed.append((article, reason))
        else:
            out.updated.append(article)
    return out

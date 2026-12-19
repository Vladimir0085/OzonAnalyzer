"""Translate Ozon Seller API finance snapshots into the normal accounting inputs."""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .excel_reader import REPORT_ACCRUAL, REPORT_REALIZATION, ReportFormatError, normalize_sku, sha256_file
from .models import AccrualRow, ParsedSource, RealizationRow
from .seller_prices import SellerPriceError

API_SHEET_PREFIX = "Seller API/"
_API_FORMAT = "ozon-analyzer-finance-v1"
_ZERO = Decimal(0)
_FEE_LABELS = {
    "MarketplaceRedistributionOfAcquiringOperation": "Эквайринг",
    "MarketplaceServiceItemDirectFlowLogistic": "Логистика",
    "MarketplaceServiceItemReturnFlowLogistic": "Обратная логистика",
    "MarketplaceServiceItemDropoffPVZ": "Обработка отправления",
    "MarketplaceServiceItemDelivToCustomer": "Доставка до места выдачи",
}


def _number(value) -> Decimal:
    try:
        result = Decimal(str(value))
        if result.is_finite():
            return result
    except InvalidOperation:
        pass
    raise SellerPriceError("Ozon вернул некорректную сумму или количество.")


def _money(value, *, optional=False) -> Decimal:
    if value in (None, {}) and optional:
        return _ZERO
    if not isinstance(value, dict):
        raise SellerPriceError("В начислениях не указана сумма операции.")
    if value.get("currency") not in ("RUB", "RUR", "", None):
        raise SellerPriceError("Начисления не в рублях — требуется отдельная сверка.")
    amount = value.get("amount")
    if optional and amount in (None, ""):
        return _ZERO
    return _number(amount)


def _records(value) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise SellerPriceError("Ozon вернул неполную детализацию начислений.")
    return value


def _rows(snapshot: dict):
    for page in snapshot["pages"]:
        yield from _records(page["accruals"])


def _catalog_key(value) -> str:
    sku = normalize_sku(value)
    return sku if sku and sku != "0" else ""


def finance_requirements(snapshots: list[dict]) -> tuple[set[str], set[str]]:
    skus, postings = set(), set()
    for snapshot in snapshots:
        for operation in _rows(snapshot):
            posting = operation.get("posting") or {}
            for product in _records(posting.get("products") or []):
                sku = _catalog_key(product.get("sku"))
                if sku:
                    skus.add(sku)
                commission = product.get("commission") or {}
                if _money(commission.get("sale_price"), optional=True) and product.get("quantity") in (None, "", 0):
                    if operation.get("unit_number"):
                        postings.add(str(operation["unit_number"]))
            for group in _records((operation.get("item_fees") or {}).get("fees") or []):
                sku = _catalog_key(group.get("sku"))
                if sku:
                    skus.add(sku)
    return skus, postings


def _posting_quantities(details: list[dict], start: date, end: date):
    result = defaultdict(list)
    for posting in details:
        for item in _records(posting.get("accruals")):
            day = date.fromisoformat(str(item.get("accrual_date"))[:10])
            if not start <= day <= end or str(item.get("type_id")) != "69":
                continue
            qty = abs(_number(item.get("quantity") or 0))
            if qty:
                commission = _money(item.get("accrued"), optional=True)
                result[(str(posting.get("posting_number")), _catalog_key(item.get("sku")), day)].append((qty, commission))
    return result


def accrual_rows(snapshots: list[dict], items: dict[str, tuple[str, str]], details: list[dict], name: str) -> list[AccrualRow]:
    days = [date.fromisoformat(snapshot["date"]) for snapshot in snapshots]
    quantities = _posting_quantities(details, min(days), max(days))
    result = []
    seen = {}
    for snapshot, day in zip(snapshots, days):
        types = snapshot.get("accrual_types_response") or {}
        types = {str(t["id"]): (t.get("name") or "", t.get("description") or "")
                 for t in _records(types.get("accrual_types") or []) if t.get("id") is not None}
        for operation in _rows(snapshot):
            operation_id = str(operation.get("accrual_id") or "")
            if not operation_id:
                raise SellerPriceError("В начислениях отсутствует идентификатор операции.")
            if operation_id in seen:
                if seen[operation_id] != operation:
                    raise SellerPriceError("В начислениях получены противоречивые копии одной операции.")
                continue
            seen[operation_id] = operation
            operation_day = date.fromisoformat(str(operation.get("date") or day)[:10])
            if operation_day != day:
                raise SellerPriceError("Дата операции не совпадает с запрошенным днём начислений.")
            total = _money(operation.get("total_amount"))
            unit = str(operation.get("unit_number") or "")
            rows = []

            def add(label, amount, sku="", qty=_ZERO, seller_price=_ZERO, group=""):
                if not amount and not qty:
                    return
                if sku and sku not in items:
                    raise SellerPriceError(f"Не удалось определить артикул Ozon для SKU {sku}.")
                article, product_name = items.get(sku, ("", ""))
                rows.append((amount, AccrualRow(name, "Начисления API", len(result) + len(rows) + 1,
                                               unit or operation_id, day, label, article, sku, product_name,
                                               float(qty), float(seller_price), float(amount), group)))

            def fee(entry, sku=""):
                type_id = str(entry.get("type_id") or "")
                title, description = types.get(type_id, ("", ""))
                label = _FEE_LABELS.get(title) or (title if any("а" <= c <= "я" or c == "ё" for c in title.lower()) else description or title)
                add(label or f"Услуга Ozon API №{type_id or '?'}", _money(entry.get("accrued")), sku)

            category = operation.get("accrued_category")
            if category == "POSTING":
                for product in _records((operation.get("posting") or {}).get("products") or []):
                    sku = _catalog_key(product.get("sku"))
                    commission = product.get("commission") or {}
                    sale = _money(commission.get("sale_price"), optional=True)
                    # The current payload may carry the final commission and a separate tariff commission.
                    # Only one belongs in the calculation; a confirmed zero is also a value.
                    reward_data = commission.get("commission")
                    if reward_data in (None, {}) or (isinstance(reward_data, dict) and reward_data.get("amount") in (None, "")):
                        reward_data = commission.get("sale_commission")
                    reward = _money(reward_data, optional=True)
                    bonus = _money(commission.get("bonus"), optional=True)
                    partner = _money(commission.get("coinvestment"), optional=True)
                    seller = abs(_money(commission.get("seller_price"), optional=True))
                    if sale or bonus or partner:
                        if not sku or not unit:
                            raise SellerPriceError("Продажа Ozon пришла без SKU или номера отправления.")
                        qty = abs(_number(product.get("quantity") or 0))
                        if not qty:
                            candidates = quantities[(unit, sku, day)]
                            exact = [candidate for candidate, amount in candidates if amount == reward]
                            if len(exact) == 1:
                                qty = exact[0]
                            elif len(candidates) == 1:
                                qty = candidates[0][0]
                        if not qty:
                            raise SellerPriceError(f"Ozon не подтвердил количество по начислению за {day:%d.%m.%Y}.")
                        sale_side = sale or (bonus + partner)
                        add("Сумма реализации" if sale_side > 0 else "Возврат суммы реализации",
                            sale, sku, qty, seller, "Продажи" if sale_side > 0 else "Возвраты")
                        group = "Продажи" if sale_side > 0 else "Возвраты"
                        add("Баллы за скидки", bonus, sku, group=group)
                        add("Программы партнёров", partner, sku, group=group)
                    add("Вознаграждение за продажу" if reward <= 0 else "Возврат вознаграждения", reward, sku)
                    delivery = product.get("delivery") or {}
                    services = _records(delivery.get("services") or [])
                    if services:
                        for entry in services:
                            fee(entry, sku)
                    else:
                        add("Доставка Ozon API без разбивки", _money(delivery.get("total_accrued"), optional=True), sku)
            elif category == "ITEM":
                for group in _records((operation.get("item_fees") or {}).get("fees") or []):
                    sku = _catalog_key(group.get("sku"))
                    for entry in _records(group.get("fees") or []):
                        fee(entry, sku)
            elif category == "NON_ITEM":
                entry = operation.get("non_item_fee")
                if entry:
                    fee(entry)
            elif category == "CONTAINER_FEES":
                for entry in _records((operation.get("container_fees") or {}).get("fees") or []):
                    fee(entry)
            if sum((amount for amount, _ in rows), _ZERO) != total:
                raise SellerPriceError(
                    f"За {day:%d.%m.%Y} разбивка начислений не совпала с итогом Ozon. "
                    "Этот период не пересчитан."
                )
            result.extend(row for _, row in rows)
    return result


def buyout_rows(snapshots: list[dict], name: str) -> list[RealizationRow]:
    result = []
    for snapshot in snapshots:
        day = date.fromisoformat(snapshot["date"])
        for item in _records(snapshot["response"]["products"]):
            amount, qty = _number(item.get("amount")), _number(item.get("quantity"))
            price = _number(item.get("buyout_price"))
            sku = _catalog_key(item.get("sku"))
            article = str(item.get("offer_id") or "").strip()
            posting = str(item.get("posting_number") or "").strip()
            if not sku or not article or not posting or qty <= 0 or abs(price * qty - amount) > Decimal("0.05"):
                raise SellerPriceError(f"Ozon вернул неполную детализацию выкупов за {day:%d.%m.%Y}.")
            result.append(RealizationRow(name, "Выкупы API", len(result) + 1, article, sku,
                                         str(item.get("name") or article), posting,
                                         float(price), float(qty), float(amount), day))
    return result


def encode_finance_source(client_id: str, kind: str, start: date, end: date, rows: list, *,
                          pending=(), manual=(), notes=()) -> bytes:
    payload = {
        "format": _API_FORMAT, "client_id": client_id, "kind": kind,
        "from": start.isoformat(), "to": end.isoformat(), "rows": [asdict(row) for row in rows],
    }
    if pending:
        payload["pending_buyout_days"] = sorted(set(pending))
    if manual:
        payload["manual_buyout_days"] = sorted(set(manual))
    if notes:
        payload["buyout_notes"] = sorted(set(notes))
    return (json.dumps(payload, ensure_ascii=False, default=date.isoformat, sort_keys=True) + "\n").encode()


def parse_finance_source(path: Path) -> ParsedSource:
    try:
        data = json.loads(path.read_bytes())
        if data["format"] != _API_FORMAT or not str(data["client_id"]).isascii() or not str(data["client_id"]).isdecimal():
            raise ValueError
        first, last = date.fromisoformat(data["from"]), date.fromisoformat(data["to"])
        rows = _records(data["rows"])
        if first > last:
            raise ValueError
        if data["kind"] == "accruals":
            accrual = []
            for row in rows:
                row["accrual_date"] = date.fromisoformat(row["accrual_date"])
                if not first <= row["accrual_date"] <= last:
                    raise ValueError
                accrual.append(AccrualRow(**row))
            return ParsedSource(path, sha256_file(path), REPORT_ACCRUAL, API_SHEET_PREFIX + data["client_id"], 0,
                                accrual_rows=accrual, period_start=first, period_end=last)
        if data["kind"] == "buyouts":
            pending = tuple(date.fromisoformat(day) for day in data.get("pending_buyout_days", []))
            manual = tuple(date.fromisoformat(day) for day in data.get("manual_buyout_days", []))
            notes = tuple(data.get("buyout_notes", []))
            if set(pending).intersection(manual) or any(not first <= day <= last for day in (*pending, *manual)):
                raise ValueError
            if not all(isinstance(note, str) for note in notes):
                raise ValueError
            buyouts = []
            for row in rows:
                row["sale_date"] = date.fromisoformat(row["sale_date"])
                if not first <= row["sale_date"] <= last:
                    raise ValueError
                buyouts.append(RealizationRow(**row))
            return ParsedSource(path, sha256_file(path), REPORT_REALIZATION, API_SHEET_PREFIX + data["client_id"], 0,
                                realization_rows=buyouts, period_start=first, period_end=last,
                                pending_buyout_days=pending, manual_buyout_days=manual, buyout_notes=notes)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, SellerPriceError):
        pass
    raise ReportFormatError(f"Повреждена сохранённая копия отчёта Ozon API: {path.name}")


def preview_finance_source(path: Path, max_rows: int) -> tuple[list[str], list[list[str]]]:
    source = parse_finance_source(path)
    headers = ["Дата", "Артикул", "SKU", "Товар", "Отправление", "Количество", "Сумма, ₽"]
    if source.report_type == REPORT_ACCRUAL:
        rows = [[r.accrual_date.strftime("%d.%m.%Y"), r.article, r.sku, r.product_name, r.accrual_id,
                 f"{r.quantity:g}", f"{r.amount:.2f}", r.accrual_type] for r in source.accrual_rows[:max_rows]]
        return headers + ["Тип начисления"], rows
    return headers, [[r.sale_date.strftime("%d.%m.%Y"), r.raw_article, r.sku, r.product_name, r.shipment,
                      f"{r.quantity:g}", f"{r.amount:.2f}"] for r in source.realization_rows[:max_rows]]

"""Read a complete Ozon FBO/FBS posting interval before exposing any lines."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from .order_files import OrderLine
from .seller_prices import SellerPriceError
from .seller_reports import _MOSCOW, _ozon_time

_PATHS = {"orders_fbo": "/v3/posting/fbo/list", "orders_fbs": "/v4/posting/fbs/list"}
_STATUS = {
    "awaiting_registration": "Ожидает регистрации",
    "acceptance_in_progress": "Идёт приёмка",
    "awaiting_approve": "Ожидает подтверждения",
    "awaiting_packaging": "Ожидает сборки",
    "awaiting_deliver": "Ожидает отгрузки",
    "arbitration": "Спор",
    "client_arbitration": "Спор с клиентом",
    "delivering": "Доставляется",
    "driver_pickup": "У водителя",
    "not_accepted": "Не принят",
    "sent_by_seller": "Отправлен продавцом",
    "delivered": "Доставлен",
    "cancelled": "Отменён",
    "canceled": "Отменён",
    "cancelled_from_split_pending": "Ожидает отмены при разделении",
}


def _required(value, field):
    if not isinstance(value, str) or not value.strip():
        raise SellerPriceError(f"В отправлении нет обязательного поля {field}.")
    return value.strip()


def _timestamp(value, field):
    try:
        at = datetime.fromisoformat(_required(value, field))
        if at.tzinfo is not None and at.year > 1970:
            return at.astimezone(_MOSCOW).isoformat(sep=" ", timespec="seconds")
    except (ValueError, OverflowError):
        pass
    raise SellerPriceError(f"Не удалось определить дату {field} с часовым поясом.")


def _money(value):
    # V3 FBO and V4 FBS use {amount, currency}. No conversion between currencies.
    if value is None:
        return None, ""
    if isinstance(value, dict):
        currency = _required(value.get("currency"), "currency").upper()
        try:
            amount = Decimal(str(value.get("amount")))
            if amount.is_finite() and 0 <= amount < 10**14 and amount == amount.quantize(Decimal("0.01")):
                return int(amount * 100), currency
        except InvalidOperation:
            pass
    raise SellerPriceError("Некорректная сумма в позиции отправления.")


def _lines(row, first, last):
    if not isinstance(row, dict):
        raise SellerPriceError("В списке Ozon повреждено отправление.")
    posting = _required(row.get("posting_number"), "posting_number")
    number = _required(row.get("order_number"), "order_number")
    accepted = _timestamp(row.get("in_process_at"), "in_process_at")
    if not first <= date.fromisoformat(accepted[:10]) <= last:
        raise SellerPriceError("Отправление вне запрошенных московских дат.")
    code = _required(row.get("status"), "status")
    if code not in _STATUS:
        raise SellerPriceError(f"Неизвестный статус отправления Ozon ({code[:60]}).")
    status = _STATUS[code]
    if code == "delivering" and row.get("substatus") == "posting_in_pickup_point":
        status = "Ожидает в ПВЗ"
    # delivering_date is handover to delivery, not receipt by the customer.
    delivered = (_timestamp(row["delivered_at"], "delivered_at")
                 if code == "delivered" and row.get("delivered_at") else "")
    products = row.get("products")
    if not isinstance(products, list) or not products:
        raise SellerPriceError("Ozon не вернул состав отправления.")
    for product in products:
        if not isinstance(product, dict):
            raise SellerPriceError("Повреждена позиция отправления.")
        sku, qty = product.get("sku"), product.get("quantity")
        if not isinstance(sku, (int, str)) or not str(sku).isascii() or not str(sku).isdigit() or not str(sku).strip("0"):
            raise SellerPriceError("В позиции отправления нет корректного SKU.")
        if type(qty) is not int or not 0 < qty <= 2**31 - 1:
            raise SellerPriceError("Некорректное количество товара в отправлении.")
        article = _required(product.get("offer_id"), "offer_id")
        # The CSV stores buyer payment per unit, but the tariff base for the whole line.
        paid, currency = _money(product.get("selling_price"))
        price, denomination = _money(product.get("price"))
        tariff = price * qty if price is not None and denomination == "RUB" else None
        if tariff is not None and tariff > 2**63 - 1:
            raise SellerPriceError("Слишком большая сумма для расчёта тарифа.")
        yield OrderLine(posting, str(sku), article, number, accepted, delivered, status, qty,
                        paid, currency, tariff)


def fetch_order_lines(post, scheme, first: date, last: date, *, cancelled):
    if scheme not in _PATHS or first > last:
        raise SellerPriceError("Неверная схема или период заказов.")
    start = datetime.combine(first, time.min, _MOSCOW)
    end = datetime.combine(last + timedelta(days=1), time.min, _MOSCOW) - timedelta(milliseconds=1)
    interval = {"since": _ozon_time(start), "to": _ozon_time(end)}
    lines, seen, postings = [], set(), set()
    cursor = ""
    for _ in range(1000):
        if cancelled():
            raise SellerPriceError("Загрузка остановлена.")
        response = post(_PATHS[scheme], {"filter": interval, "dir": "ASC", "limit": 100, "cursor": cursor})
        if cancelled():
            raise SellerPriceError("Загрузка остановлена.")
        rows, more = response.get("postings"), response.get("has_next")
        if not isinstance(rows, list) or not isinstance(more, bool) or (not rows and (cursor or more)):
            raise SellerPriceError("Неполная страница отправлений или нет признака окончания списка.")
        for row in rows:
            items = list(_lines(row, first, last))
            if items[0].posting in postings or len({item.sku for item in items}) != len(items):
                raise SellerPriceError("Ozon повторил отправление или SKU в нём.")
            postings.add(items[0].posting)
            lines.extend(items)
        if not more:
            return lines
        cursor = response.get("cursor")
        if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
            raise SellerPriceError("Нет нового указателя следующей страницы отправлений.")
        seen.add(cursor)
    raise SellerPriceError("Слишком много страниц отправлений. Список не завершён.")

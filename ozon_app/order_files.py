"""Read Ozon posting CSVs without using names, addresses or row positions as identifiers."""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .excel_reader import normalize_sku, normalize_text
from .seller_prices import SellerPriceError
from .seller_reports import _MOSCOW

SCHEMES = ("orders_fbo", "orders_fbs")
_REQUIRED = {"номер отправления", "принят в обработку", "статус", "артикул", "sku", "количество"}


def status_group(status: str) -> str:
    return {"доставлен": "delivered", "отменен": "cancelled"}.get(normalize_text(status).replace("ё", "е"), "open")


def _time(text: str) -> str:
    if not text.strip():
        return ""
    for parse in (datetime.fromisoformat, lambda s: datetime.strptime(s, "%d.%m.%Y %H:%M:%S"),
                  lambda s: datetime.strptime(s, "%d.%m.%Y %H:%M")):
        try:
            value = parse(text.strip())
            if value.tzinfo:
                value = value.astimezone(_MOSCOW)
            return value.isoformat(sep=" ", timespec="seconds")
        except ValueError:
            pass
    raise ValueError


def _cents(text: str) -> int | None:
    if not text.strip():
        return None
    amount = Decimal("".join(text.split()).replace(",", ".")) * 100
    if not amount.is_finite() or amount != amount.to_integral_value():
        raise ValueError
    return int(amount)


@dataclass(frozen=True)
class OrderLine:
    posting: str
    sku: str
    article: str
    number: str
    accepted: str
    delivered: str
    status: str
    qty: int
    paid: int | None
    currency: str
    tariff: int | None

    @property
    def key(self):
        return self.posting, self.sku


@dataclass
class OrderFile:
    headers: dict[str, str]
    raw: dict[tuple[str, str], dict[str, str]]
    lines: list[OrderLine]
    scheme: str | None


def parse_orders(contents: bytes, scheme: str | None = None) -> OrderFile:
    try:
        try:
            text = contents.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = contents.decode("cp1251")
        for delimiter in (";", ",", "\t"):
            reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
            for _, header in zip(range(6), reader):
                names = [normalize_text(c) for c in header]
                if not _REQUIRED.issubset(names):
                    continue
                if len(set(names)) != len(names):
                    raise ValueError
                detected = ("orders_fbs" if "код этикетки" in names else
                            "orders_fbo" if "объект размещения" in names else None)
                if detected and scheme and detected != scheme:
                    raise SellerPriceError("Схема в CSV не совпадает с запрошенной схемой FBO/FBS.")
                raw, lines = {}, []
                for cells in reader:
                    if not any(v.strip() for v in cells):
                        continue
                    if len(cells) != len(names):
                        raise ValueError
                    r = dict(zip(names, cells))
                    qty = Decimal(r["количество"].strip().replace(",", "."))
                    if not qty.is_finite() or qty <= 0 or qty != qty.to_integral_value():
                        raise ValueError
                    line = OrderLine(r["номер отправления"].strip(), normalize_sku(r["sku"]), r["артикул"].strip(),
                                     r.get("номер заказа", "").strip(), _time(r["принят в обработку"]),
                                     _time(r.get("дата доставки", "")), r["статус"].strip(), int(qty),
                                     _cents(r.get("оплачено покупателем", "")), r.get("код валюты покупателя", "").strip().upper(),
                                     _cents(r.get("сумма для расчета тарифа", "")))
                    if not all((line.posting, line.sku, line.article, line.accepted, line.status)):
                        raise ValueError
                    if line.key in raw:
                        raise SellerPriceError("В CSV повторяются отправление и SKU; количество неоднозначно.")
                    raw[line.key] = r
                    lines.append(line)
                return OrderFile(dict(zip(names, header)), raw, lines, detected or scheme)
    except (UnicodeError, csv.Error, InvalidOperation, ValueError, OverflowError):
        raise SellerPriceError("CSV заказов содержит неполную строку, неверную дату, количество или цену.") from None
    raise SellerPriceError("В CSV заказов нет обязательных полей: отправление, SKU, артикул, дата, статус и количество.")


def merge_csv(old: OrderFile, new: OrderFile) -> bytes:
    headers = old.headers | new.headers
    rows = old.raw | new.raw
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(headers.values())
    for row in sorted(rows.values(), key=lambda r: (r["принят в обработку"], r["номер отправления"], r["sku"])):
        writer.writerow([row.get(h, "") for h in headers])
    return stream.getvalue().encode("utf-8-sig")

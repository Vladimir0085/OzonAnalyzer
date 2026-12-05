from __future__ import annotations

import csv
import io
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


SELLER_PRICE = "seller"
SITE_PRICE = "site"
_REPORT_LIMIT = 16 * 1024 * 1024


class SellerPriceError(ValueError):
    """Safe message for the app. Never includes credentials or raw API responses."""


@dataclass(frozen=True)
class SellerCredentials:
    client_id: str
    api_key: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.client_id.isascii() or not self.client_id.isdecimal():
            raise SellerPriceError("Client ID должен состоять из цифр.")
        if not self.api_key or not self.api_key.isascii() or not all("!" <= c <= "~" for c in self.api_key):
            raise SellerPriceError("Введите API-ключ Ozon из кабинета продавца.")


@dataclass(frozen=True)
class PriceSnapshot:
    kind: str
    observed_at: str
    prices: dict[str, int]  # Копейки; не округляем входные цены до целого рубля.


@dataclass(frozen=True)
class PriceSyncResult:
    snapshots: tuple[PriceSnapshot, ...]
    site_error: str = ""


def _kopecks(value: object) -> int | None:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    raw = "".join(str(value).split()).removesuffix("₽").replace(",", ".")
    try:
        price = Decimal(raw)
        if not price.is_finite() or not 0 < price <= 10**10:
            return None
        number = price * 100
        return int(number) if number == number.to_integral_value() else None
    except InvalidOperation:
        return None


def parse_site_prices(contents: bytes) -> dict[str, int]:
    try:
        try:
            text = contents.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = contents.decode("cp1251")
        lines = text.splitlines(keepends=True)
        if lines and lines[0].strip().casefold().startswith("sep="):
            lines.pop(0)
        for delimiter in (";", ",", "\t"):
            reader = csv.reader(lines, delimiter=delimiter)
            header = [" ".join(cell.split()).casefold() for cell in next(reader, [])]
            if "артикул" not in header or "цена на сайте" not in header:
                continue
            sku, price = header.index("артикул"), header.index("цена на сайте")
            result: dict[str, int] = {}
            for row in reader:
                if len(row) <= max(sku, price) or not row[sku].strip():
                    continue
                value = _kopecks(row[price])
                if value is not None:
                    article = row[sku].strip()
                    if article in result and result[article] != value:
                        raise SellerPriceError("Ozon вернул две разные цены на сайте для одного артикула.")
                    result[article] = value
            return result
    except (UnicodeError, csv.Error):
        raise SellerPriceError("Не удалось прочитать товарный CSV Ozon.") from None
    raise SellerPriceError("В товарном CSV Ozon нет колонок «Артикул» и «Цена на сайте».")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SellerPriceClient:
    def __init__(self, credentials: SellerCredentials):
        self._credentials = credentials
        self._opener = build_opener(_NoRedirect())

    def sync(self) -> PriceSyncResult:
        prices = self.fetch_seller_prices()
        current = PriceSnapshot(SELLER_PRICE, _timestamp(), prices)
        if not current.prices:
            return PriceSyncResult((current,))
        try:
            site_prices = self.fetch_site_prices()
            website = PriceSnapshot(SITE_PRICE, _timestamp(), site_prices)
            return PriceSyncResult((current, website))
        except SellerPriceError as exc:
            return PriceSyncResult((current,), str(exc))

    def fetch_seller_prices(self) -> dict[str, int]:
        result: dict[str, int] = {}
        seen_cursors = {""}
        cursor = ""
        while True:
            page = self._post("/v5/product/info/prices", {
                "cursor": cursor, "filter": {"visibility": "ALL"}, "limit": 1000,
            })
            items = page.get("items")
            if not isinstance(items, list):
                raise SellerPriceError("Ozon изменил формат ответа о текущих ценах.")
            for item in items:
                if not isinstance(item, dict):
                    raise SellerPriceError("Некорректная строка цены в ответе Ozon.")
                article = item.get("offer_id")
                price = item.get("price")
                if not isinstance(article, str) or not article.strip() or not isinstance(price, dict):
                    continue
                if price.get("currency_code") not in (None, "", "RUB"):
                    continue
                # Цена с акциями продавца; price — цена без этих акций.
                value = _kopecks(price.get("marketing_seller_price")) or _kopecks(price.get("price"))
                if value is not None:
                    article = article.strip()
                    if article in result and result[article] != value:
                        raise SellerPriceError("Ozon вернул две разные текущие цены для одного артикула.")
                    result[article] = value
            new_cursor = page.get("cursor")
            if not new_cursor or not items:
                return result
            if not isinstance(new_cursor, str) or new_cursor in seen_cursors or len(seen_cursors) >= 100:
                raise SellerPriceError("Не удалось получить все страницы цен Ozon.")
            seen_cursors.add(new_cursor)
            cursor = new_cursor

    def fetch_site_prices(self) -> dict[str, int]:
        report = self._post("/v1/report/products/create", {
            "offer_id": [], "sku": [], "visibility": "ALL", "language": "DEFAULT",
        }).get("result")
        code = report.get("code") if isinstance(report, dict) else None
        if not isinstance(code, str) or not code:
            raise SellerPriceError("Ozon не вернул номер товарного отчёта.")
        for index in range(16):
            if index:
                time.sleep(2)
            response = self._post("/v1/report/info", {"code": code}).get("result")
            if not isinstance(response, dict):
                raise SellerPriceError("Ozon вернул неполный статус товарного отчёта.")
            status = response.get("status")
            if status == "success":
                return parse_site_prices(self._download(response.get("file")))
            if status not in ("waiting", "processing"):
                raise SellerPriceError("Ozon не сформировал товарный отчёт.")
        raise SellerPriceError("Товарный отчёт Ozon ещё не готов. Повторите обновление позже.")

    def _post(self, path: str, payload: dict) -> dict:
        request = Request(
            "https://api-seller.ozon.ru" + path, data=json.dumps(payload).encode(),
            headers={
                "Client-Id": self._credentials.client_id, "Api-Key": self._credentials.api_key,
                "Content-Type": "application/json",
            },
        )
        try:
            value = json.loads(self._read(request))
        except (ValueError, UnicodeError) as exc:
            if isinstance(exc, SellerPriceError):
                raise
            raise SellerPriceError("Ozon вернул данные в неожиданном формате.") from None
        if not isinstance(value, dict):
            raise SellerPriceError("Ozon вернул данные в неожиданном формате.")
        return value

    def _download(self, url: object) -> bytes:
        try:
            parts = urlsplit(url if isinstance(url, str) else "")
            host = parts.hostname or ""
            allowed = any(host == domain or host.endswith("." + domain) for domain in ("ozone.ru", "ozon.ru"))
            if (parts.scheme == "https" and allowed and not parts.username and not parts.password
                    and parts.port in (None, 443)):
                return self._read(Request(url))
        except SellerPriceError:
            raise
        except ValueError:
            pass
        raise SellerPriceError("Ссылка на товарный отчёт не принадлежит Ozon.")

    def _read(self, request: Request) -> bytes:
        try:
            with self._opener.open(request, timeout=15) as response:
                data = response.read(_REPORT_LIMIT + 1)
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise SellerPriceError("Ozon отказал в доступе. Проверьте Client ID, ключ и права на чтение.") from None
            if exc.code == 429:
                raise SellerPriceError("Ozon ограничил частоту запросов. Повторите обновление позже.") from None
            raise SellerPriceError(f"Ozon не ответил на запрос данных (HTTP {exc.code}).") from None
        except (URLError, OSError):
            raise SellerPriceError("Не удалось связаться с Ozon. Проверьте интернет и повторите.") from None
        if len(data) > _REPORT_LIMIT:
            raise SellerPriceError("Выгрузка Ozon превысила допустимый размер.")
        return data

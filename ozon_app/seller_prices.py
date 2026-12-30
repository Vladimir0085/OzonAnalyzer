from __future__ import annotations

import codecs
import csv
import io
import json
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


SELLER_PRICE = "seller"
SITE_PRICE = "site"
_REPORT_LIMIT = 16 * 1024 * 1024
# Под нагрузкой рукопожатие TLS с api-seller.ozon.ru наблюдалось до ~20 сек.
# 15 секунд обрывали ещё живой запрос; даём запас и отдельно повторяем
# только временно недоступный отчёт о ценах на сайте.
SELLER_API_TIMEOUT = 30
PRICE_RETRY_DELAYS = (5, 15, 30)


class SellerPriceError(ValueError):
    """Safe message for the app. Never includes credentials or raw API responses."""


class SellerConnectionError(SellerPriceError):
    """A transient transport failure, distinct from a refused or malformed response."""


class SellerRateLimitError(SellerPriceError):
    def __init__(self, retry_after: str | None = None) -> None:
        value = (retry_after or "").strip()
        self.retry_after = int(value) if len(value) <= 12 and value.isascii() and value.isdecimal() else None
        message = "Ozon ограничил частоту запросов. "
        if self.retry_after:
            message += f"Повторите не раньше чем через {self.retry_after} сек."
        else:
            message += "Повторите обновление позже."
        super().__init__(message)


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


def _site_prices_from_rows(rows: Iterable[Sequence[object]]) -> dict[str, int] | None:
    pending = iter(rows)
    for _, row in zip(range(10), pending):
        header = [_report_header(cell) for cell in row]
        article_column = next((header.index(name) for name in ("артикул продавца", "артикул") if name in header), None)
        price_column = next((header.index(name) for name in (
            "цена на сайте", "текущая цена с учётом скидки",
        ) if name in header), None)
        if article_column is not None and price_column is not None:
            break
    else:
        return None

    result: dict[str, int] = {}
    for row in pending:
        if len(row) <= max(article_column, price_column):
            continue
        raw_article = row[article_column]
        if not isinstance(raw_article, (str, int)) or isinstance(raw_article, bool):
            continue
        article = str(raw_article).strip()
        value = _kopecks(row[price_column])
        if article and value is not None:
            if article in result and result[article] != value:
                raise SellerPriceError("Ozon вернул две разные цены на сайте для одного артикула.")
            result[article] = value
    return result


def _report_header(value: object) -> str:
    if not isinstance(value, str):
        return ""
    name = " ".join(value.split()).casefold()
    for suffix in (", ₽", ",₽", ", руб.", ", руб"):
        if name.endswith(suffix):
            return name.removesuffix(suffix).rstrip()
    return name


def parse_site_prices(contents: bytes) -> dict[str, int]:
    try:
        if contents.startswith(b"PK"):
            return _xlsx_site_prices(contents)
        if contents.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = contents.decode("utf-16")
        else:
            try:
                text = contents.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = contents.decode("cp1251")
        for delimiter in (";", ",", "\t"):
            result = _site_prices_from_rows(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
            if result is not None:
                return result
    except SellerPriceError:
        raise
    except (csv.Error, BadZipFile, InvalidFileException, ParseError, KeyError, ValueError, OSError, RuntimeError):
        raise SellerPriceError("Не удалось прочитать товарный отчёт Ozon.") from None
    raise SellerPriceError("В товарном отчёте Ozon не найдена пара колонок: артикул и цена на сайте.")


def _xlsx_site_prices(contents: bytes) -> dict[str, int]:
    with ZipFile(io.BytesIO(contents)) as archive:
        entries = archive.infolist()
        if len(entries) > 4096 or sum(entry.file_size for entry in entries) > 64 * 1024 * 1024:
            raise SellerPriceError("Товарный отчёт Ozon слишком большой для чтения.")
    workbook = load_workbook(io.BytesIO(contents), read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in workbook.worksheets:
            # Ozon's streaming export can declare A1 as the sheet dimension.
            sheet.reset_dimensions()
            result = _site_prices_from_rows(sheet.iter_rows(values_only=True))
            if result is not None:
                return result
    finally:
        workbook.close()
    raise SellerPriceError("В товарном отчёте Ozon не найдена пара колонок: артикул и цена на сайте.")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SellerPriceClient:
    def __init__(self, credentials: SellerCredentials, *, journal_db=None):
        self._credentials = credentials
        self._opener = build_opener(_NoRedirect())
        self._journal_db = journal_db

    def sync(self, *, waiting=lambda _seconds: None, cancelled=lambda: False) -> PriceSyncResult:
        prices = self.fetch_seller_prices()
        current = PriceSnapshot(SELLER_PRICE, _timestamp(), prices)
        if not current.prices:
            return PriceSyncResult((current,))
        try:
            # Цены продавца уже получены. Повторяем только сайтовый отчёт,
            # не расходуя повторно лимит на основной запрос цен.
            from .seller_accrual_period import retry_ozon_request
            site_prices = retry_ozon_request(
                self.fetch_site_prices, waiting=waiting, cancelled=cancelled,
                delays=PRICE_RETRY_DELAYS,
            )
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
            try:
                value = json.loads(self._read(request))
            except SellerPriceError:
                raise
            except (ValueError, UnicodeError):
                raise SellerPriceError("Ozon вернул данные в неожиданном формате.") from None
            if not isinstance(value, dict):
                raise SellerPriceError("Ozon вернул данные в неожиданном формате.")
        except SellerPriceError as exc:
            self._log_request(path, "failed", str(exc))
            raise
        self._log_request(path, "success", "Ответ API получен. Результат обработки указан отдельно.")
        return value

    def _log_request(self, operation, status, summary):
        if self._journal_db is not None:
            from .marketplace_journal import OZON_API, record
            record(self._journal_db, OZON_API, operation, status, summary, technical=True)

    def _download(self, url: object) -> bytes:
        operation = "Скачивание файла отчёта"
        try:
            parts = urlsplit(url if isinstance(url, str) else "")
            host = parts.hostname or ""
            allowed = any(host == domain or host.endswith("." + domain) for domain in ("ozone.ru", "ozon.ru"))
            if (parts.scheme == "https" and allowed and not parts.username and not parts.password
                    and parts.port in (None, 443)):
                data = self._read(Request(url))
                self._log_request(operation, "success", f"Файл получен: {len(data)} байт.")
                return data
        except SellerPriceError as exc:
            self._log_request(operation, "failed", str(exc))
            raise
        except ValueError:
            pass
        message = "Ссылка на товарный отчёт не принадлежит Ozon."
        self._log_request(operation, "failed", message)
        raise SellerPriceError(message)

    def _read(self, request: Request) -> bytes:
        try:
            with self._opener.open(request, timeout=SELLER_API_TIMEOUT) as response:
                data = response.read(_REPORT_LIMIT + 1)
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise SellerPriceError("Ozon отказал в доступе. Проверьте Client ID, ключ и права на чтение.") from None
            if exc.code == 429:
                raise SellerRateLimitError(exc.headers.get("Retry-After") if exc.headers else None) from None
            raise SellerPriceError(f"Ozon не ответил на запрос данных (HTTP {exc.code}).") from None
        except (URLError, OSError, HTTPException):
            raise SellerConnectionError("Не удалось связаться с Ozon. Проверьте интернет и повторите.") from None
        if len(data) > _REPORT_LIMIT:
            raise SellerPriceError("Выгрузка Ozon превысила допустимый размер.")
        return data

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, time as day_time, timedelta, timezone
from pathlib import Path

from .seller_prices import SellerCredentials, SellerPriceClient, SellerPriceError


REPORT_NAMES = {
    "orders_fbs": "Заказы FBS",
    "orders_fbo": "Заказы FBO",
    "accruals": "Начисления",
    "buyouts": "Выкупы маркетплейсом",
}
_MOSCOW = timezone(timedelta(hours=3))
_ORDERS_CREATE = "/v1/report/postings/create"
_ACCRUALS_DAY = "/v1/finance/accrual/by-day"
_ACCRUAL_TYPES = "/v1/finance/accrual/types"
_BUYOUTS = "/v1/finance/products/buyout"
_MAX_PAGES = 200


@dataclass(frozen=True, slots=True)
class SellerReportSnapshot:
    kind: str
    day: date
    contents: bytes
    rows: int


class SellerReportsClient(SellerPriceClient):
    """Fetches complete read-only report snapshots for one report date."""

    def __init__(self, credentials: SellerCredentials, *, journal_db=None) -> None:
        super().__init__(credentials, journal_db=journal_db)
        self._accrual_types: dict | None = None

    def fetch_report(self, kind: str, day: date) -> SellerReportSnapshot:
        if kind == "accruals":
            return self._fetch_accruals(day)
        if kind == "buyouts":
            return self._fetch_buyouts(day)
        if kind in ("orders_fbs", "orders_fbo"):
            return self._fetch_orders(kind, day)
        raise SellerPriceError("Неизвестный вид отчёта Ozon.")

    def _fetch_orders(self, kind: str, day: date) -> SellerReportSnapshot:
        return self.fetch_orders_period(kind, day, day)

    def fetch_order_lines(self, kind: str, first: date, last: date, *, cancelled=lambda: False):
        from .order_api import fetch_order_lines
        return fetch_order_lines(self._post, kind, first, last, cancelled=cancelled)

    def fetch_volume_steps(self, skus):
        """Read only successful SKU settings. A missing SKU does not mean a zero discount."""
        raw = self._post("/v1/product/stairway-discount/by-quantity/get", {"skus": sorted(skus)})
        settings = {}
        for item in raw.get("stairways") or ():
            sku = str(item.get("sku"))
            if sku not in skus or item.get("status") != "SUCCESS":
                continue
            if item.get("enabled") is False:
                settings[sku] = []
            elif item.get("enabled") is True:
                levels = (item.get("stairway") or {}).get("steps") or ()
                if levels:
                    pairs = [(int(t["quantity"]), float(t["discount"])) for t in levels]
                    if len({n for n, _ in pairs}) == len(pairs) and all(n > 0 and 0 <= d < 100 for n, d in pairs):
                        settings[sku] = sorted(pairs)
        return settings

    def fetch_orders_period(self, kind: str, first: date, last: date) -> SellerReportSnapshot:
        start = datetime.combine(first, day_time.min, _MOSCOW)
        end = datetime.combine(last + timedelta(days=1), day_time.min, _MOSCOW) - timedelta(milliseconds=1)
        reply = self._post(_ORDERS_CREATE, {
            "filter": {
                "processed_at_from": _ozon_time(start),
                "processed_at_to": _ozon_time(end),
                "delivery_schema": [kind.removeprefix("orders_")],
            },
            "with": {"analytics_data": True},
            "language": "DEFAULT",
        })
        result = reply.get("result")
        code = result.get("code") if isinstance(result, dict) else None
        if not isinstance(code, str) or not code:
            raise SellerPriceError("Ozon не вернул номер отчёта о заказах.")
        for check in range(21):
            if check:
                time.sleep(2)
            response = self._post("/v1/report/info", {"code": code}).get("result")
            if not isinstance(response, dict):
                raise SellerPriceError("Ozon вернул неполный статус отчёта о заказах.")
            status = response.get("status")
            if status == "success":
                contents = self._download(response.get("file"))
                return SellerReportSnapshot(kind, last, contents, _count_postings(contents))
            if status not in ("waiting", "processing"):
                raise SellerPriceError("Ozon не сформировал отчёт о заказах.")
        raise SellerPriceError("Отчёт о заказах ещё не готов. Повторите загрузку позже.")

    def _fetch_accruals(self, day: date) -> SellerReportSnapshot:
        day_text = day.isoformat()
        pages = []
        total = 0
        seen = {""}
        token = ""
        for _ in range(_MAX_PAGES):
            response = self._post(_ACCRUALS_DAY, {"date": day_text, "last_id": token})
            rows = _read_list(response, "accruals", "начислений")
            next_id = response.get("last_id")
            if not isinstance(next_id, str):
                raise SellerPriceError("Ozon вернул начисления без признака окончания выгрузки.")
            pages.append(response)
            total += len(rows)
            if not next_id:
                # The separate type dictionary is stored with the raw records
                # so the control audit can reconcile amounts by operation.
                if self._accrual_types is None:
                    self._accrual_types = self._post(_ACCRUAL_TYPES, {})
                return _json_report("accruals", day, _ACCRUALS_DAY, {
                    "pages": pages,
                    "accrual_types_response": self._accrual_types,
                }, total)
            if next_id in seen:
                raise SellerPriceError("Ozon повторил страницу начислений. Выгрузка не завершена.")
            seen.add(next_id)
            token = next_id
        raise SellerPriceError("Ozon не вернул все страницы начислений за день.")

    def _fetch_buyouts(self, day: date) -> SellerReportSnapshot:
        day_text = day.isoformat()
        response = self._post(_BUYOUTS, {"date_from": day_text, "date_to": day_text})
        rows = _read_list(response, "products", "выкупов")
        return _json_report("buyouts", day, _BUYOUTS, {"response": response}, len(rows))

    def fetch_posting_details(self, numbers: list[str]) -> list[dict]:
        result = []
        for first in range(0, len(numbers), 200):
            response = self._post("/v1/finance/accrual/postings", {"posting_numbers": numbers[first:first + 200]})
            result.extend(_read_list(response, "posting_accruals", "начислений по отправлениям"))
        return result

    def fetch_sku_products(self, skus: list[str]) -> dict[str, tuple[str, str]]:
        result = {}
        requested = set(skus)
        for first in range(0, len(skus), 1000):
            response = self._post("/v3/product/info/list", {"sku": skus[first:first + 1000]})
            for item in _read_list(response, "items", "товаров"):
                article = str(item.get("offer_id") or "").strip()
                if not article:
                    continue
                sources = item.get("sources") or []
                values = {str(item.get("sku")), *(str(s.get("sku")) for s in sources if isinstance(s, dict))}
                for sku in requested.intersection(values):
                    old = result.get(sku)
                    if old is not None and old[0] != article:
                        raise SellerPriceError(f"Ozon связал SKU {sku} с разными артикулами.")
                    result[sku] = (article, str(item.get("name") or article))
        return result


def _ozon_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _read_list(response: dict, key: str, name: str) -> list:
    rows = response.get(key)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise SellerPriceError(f"Ozon вернул отчёт без списка {name}.")
    return rows


def _json_report(kind: str, day: date, endpoint: str, contents: dict, count: int) -> SellerReportSnapshot:
    data = {
        "report": kind,
        "date": day.isoformat(),
        "source": endpoint,
        "downloaded_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **contents,
    }
    return SellerReportSnapshot(kind, day, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode(), count)


def _count_postings(contents: bytes) -> int:
    """Do not replace an existing file with an error page or a malformed CSV."""
    try:
        try:
            text = contents.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = contents.decode("cp1251")
        required = {"номер отправления", "артикул", "принят в обработку"}
        for sep in (";", ",", "\t"):
            reader = csv.reader(io.StringIO(text, newline=""), delimiter=sep, strict=True)
            for _, row in zip(range(6), reader):
                if required.issubset({" ".join(cell.split()).casefold() for cell in row}):
                    width = len(row)
                    count = 0
                    for values in reader:
                        if not any(cell.strip() for cell in values):
                            continue
                        if len(values) != width:
                            raise SellerPriceError("Отчёт о заказах оборвался или содержит неполную строку.")
                        count += 1
                    return count
    except (UnicodeError, csv.Error):
        raise SellerPriceError("Не удалось прочитать выгрузку заказов Ozon.") from None
    raise SellerPriceError("Ozon вернул файл без необходимых полей отчёта о заказах.")


def ozon_today() -> date:
    return datetime.now(_MOSCOW).date()


def account_folder(root: Path, client_id: str) -> Path:
    if not client_id.isascii() or not client_id.isdecimal():
        raise ValueError("Не удалось определить кабинет.")
    return root / "ozon-api" / client_id


def save_snapshot(root: Path, client_id: str, report: SellerReportSnapshot) -> tuple[Path, bool]:
    if report.kind not in REPORT_NAMES:
        raise ValueError("Не удалось определить вид отчёта.")
    folder = account_folder(root, client_id) / report.day.isoformat()
    extension = ".csv" if report.kind.startswith("orders_") else ".json"
    path = folder / (report.kind + extension)
    existed = path.exists()
    atomic_write_report(path, report.contents)
    return path, existed


def atomic_write_report(path: Path, contents: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # A failed download or write never truncates the last valid snapshot.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="download-", delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(contents)
            output.close()
            os.replace(temp, path)
        finally:
            output.close()
            temp.unlink(missing_ok=True)

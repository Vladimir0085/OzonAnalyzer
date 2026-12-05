from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .seller_prices import SellerPriceError
from .seller_reports import (
    _ACCRUALS_DAY, _BUYOUTS, _MOSCOW, SellerReportsClient, account_folder, atomic_write_report, save_snapshot,
)


@dataclass(frozen=True, slots=True)
class AccrualPlan:
    current: tuple[date, ...]
    previous_missing: tuple[date, ...]
    older_missing: tuple[date, ...]

    @property
    def days(self) -> tuple[date, ...]:
        # Process chronologically so an unfinished report for today cannot block earlier days.
        return self.older_missing + self.previous_missing + self.current


@dataclass(frozen=True, slots=True)
class AccrualPeriodResult:
    folder: Path
    plan: AccrualPlan
    saved: int
    rows: int
    failed_on: date | None = None
    error: str = ""
    unavailable: tuple[date, ...] = ()


def _days_between(start: date, end: date) -> Iterator[date]:
    for offset in range((end - start).days + 1):
        yield start + timedelta(days=offset)


def _pending_path(folder: Path, kind: str) -> Path:
    return folder / ("pending_accrual_days.json" if kind == "accruals" else "pending_buyout_days.json")


def _pending_days(folder: Path, kind: str) -> set[date]:
    try:
        body = _pending_path(folder, kind).read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    try:
        items = json.loads(body)
        if not isinstance(items, list):
            raise ValueError
        return {date.fromisoformat(item) for item in items}
    except (TypeError, ValueError):
        raise SellerPriceError("Не удалось прочитать список незавершённых загрузок Ozon.") from None


def read_day_snapshot(folder: Path, day: date, kind: str, *, closed: bool = False) -> dict | None:
    try:
        snapshot = json.loads((folder / day.isoformat() / f"{kind}.json").read_bytes())
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("date") != day.isoformat()
            or snapshot.get("report") != kind
            or snapshot.get("source") != (_ACCRUALS_DAY if kind == "accruals" else _BUYOUTS)
        ):
            return None
        stamp = datetime.fromisoformat(snapshot.get("downloaded_at_utc", ""))
        if stamp.tzinfo is None or (closed and stamp.astimezone(_MOSCOW).date() <= day):
            return None
        if kind == "buyouts":
            response = snapshot.get("response")
            records = response.get("products") if isinstance(response, dict) else None
            return snapshot if isinstance(records, list) and all(isinstance(r, dict) for r in records) else None
        pages = snapshot.get("pages")
        if not isinstance(pages, list) or not pages:
            return None
        tokens: set[str] = set()
        for i, page in enumerate(pages):
            if not isinstance(page, dict) or not isinstance(page.get("accruals"), list):
                return None
            token = page.get("last_id")
            if i == len(pages) - 1:
                return snapshot if token == "" else None
            if not isinstance(token, str) or not token or token in tokens:
                return None
            tokens.add(token)
    except (OSError, TypeError, ValueError):
        pass
    return None


def has_closed_day_snapshot(folder: Path, day: date) -> bool:
    return read_day_snapshot(folder, day, "accruals", closed=True) is not None


def plan_accrual_period(root: Path, client_id: str, today: date, *, kind: str = "accruals") -> AccrualPlan:
    folder = account_folder(root, client_id)
    current_start = today.replace(day=1)
    previous_end = current_start - timedelta(days=1)
    previous_start = previous_end.replace(day=1)
    current = tuple(_days_between(current_start, today))
    previous_missing = tuple(day for day in _days_between(previous_start, previous_end)
                             if read_day_snapshot(folder, day, kind, closed=True) is None)
    older_missing = tuple(day for day in sorted(_pending_days(folder, kind))
                          if day < previous_start and read_day_snapshot(folder, day, kind, closed=True) is None)
    return AccrualPlan(current, previous_missing, older_missing)


def download_accrual_period(
    client: SellerReportsClient,
    root: Path,
    client_id: str,
    today: date,
    *,
    progress: Callable[[date, int, int], None] = lambda _day, _done, _total: None,
    cancelled: Callable[[], bool] = lambda: False,
    kind: str = "accruals",
    current_first: bool = False,
) -> AccrualPeriodResult:
    folder = account_folder(root, client_id)
    plan = plan_accrual_period(root, client_id, today, kind=kind)
    # Record dates before asking Ozon so an interruption cannot hide an older gap.
    pending = _pending_path(folder, kind)
    atomic_write_report(pending, json.dumps([day.isoformat() for day in plan.days]).encode())

    ordered = plan.current + plan.older_missing + plan.previous_missing if current_first else plan.days
    rows = 0
    for done, day in enumerate(ordered):
        if cancelled():
            return AccrualPeriodResult(folder, plan, done, rows, day, "Загрузка остановлена.", ordered[done:])
        progress(day, done, len(ordered))
        try:
            snapshot = client.fetch_report(kind, day)
            if cancelled():
                return AccrualPeriodResult(folder, plan, done, rows, day, "Загрузка остановлена.", ordered[done:])
            save_snapshot(root, client_id, snapshot)
        except SellerPriceError as error:
            return AccrualPeriodResult(folder, plan, done, rows, day, str(error), ordered[done:])
        except OSError:
            return AccrualPeriodResult(folder, plan, done, rows, day, "Не удалось сохранить отчёт.", ordered[done:])
        except Exception:
            return AccrualPeriodResult(folder, plan, done, rows, day, "Не удалось обработать ответ Ozon.", ordered[done:])
        rows += snapshot.rows

    try:
        pending.unlink(missing_ok=True)
    except OSError:
        # Successfully saved dates will be recognized even if the marker remains.
        pass
    return AccrualPeriodResult(folder, plan, len(plan.days), rows)

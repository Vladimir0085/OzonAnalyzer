from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .seller_prices import SellerPriceError
from .seller_reports import (
    _ACCRUALS_DAY, _MOSCOW, SellerReportsClient, account_folder, atomic_write_report, save_snapshot,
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


def _days_between(start: date, end: date) -> Iterator[date]:
    for offset in range((end - start).days + 1):
        yield start + timedelta(days=offset)


def _pending_path(folder: Path) -> Path:
    return folder / "pending_accrual_days.json"


def _pending_days(folder: Path) -> set[date]:
    try:
        body = _pending_path(folder).read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    try:
        items = json.loads(body)
        if not isinstance(items, list):
            raise ValueError
        return {date.fromisoformat(item) for item in items}
    except (TypeError, ValueError):
        raise SellerPriceError("Не удалось прочитать список незавершённых загрузок начислений.") from None


def has_closed_day_snapshot(folder: Path, day: date) -> bool:
    try:
        snapshot = json.loads((folder / day.isoformat() / "accruals.json").read_bytes())
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("date") != day.isoformat()
            or snapshot.get("report") != "accruals"
            or snapshot.get("source") != _ACCRUALS_DAY
        ):
            return False
        stamp = datetime.fromisoformat(snapshot.get("downloaded_at_utc", ""))
        if stamp.tzinfo is None or stamp.astimezone(_MOSCOW).date() <= day:
            return False
        pages = snapshot.get("pages")
        if not isinstance(pages, list) or not pages:
            return False
        tokens: set[str] = set()
        for i, page in enumerate(pages):
            if not isinstance(page, dict) or not isinstance(page.get("accruals"), list):
                return False
            token = page.get("last_id")
            if i == len(pages) - 1:
                return token == ""
            if not isinstance(token, str) or not token or token in tokens:
                return False
            tokens.add(token)
        return False
    except (OSError, TypeError, ValueError):
        return False


def plan_accrual_period(root: Path, client_id: str, today: date) -> AccrualPlan:
    folder = account_folder(root, client_id)
    current_start = today.replace(day=1)
    previous_end = current_start - timedelta(days=1)
    previous_start = previous_end.replace(day=1)
    current = tuple(_days_between(current_start, today))
    previous_missing = tuple(day for day in _days_between(previous_start, previous_end)
                             if not has_closed_day_snapshot(folder, day))
    older_missing = tuple(day for day in sorted(_pending_days(folder))
                          if day < previous_start and not has_closed_day_snapshot(folder, day))
    return AccrualPlan(current, previous_missing, older_missing)


def download_accrual_period(
    client: SellerReportsClient,
    root: Path,
    client_id: str,
    today: date,
    *,
    progress: Callable[[date, int, int], None] = lambda _day, _done, _total: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> AccrualPeriodResult:
    folder = account_folder(root, client_id)
    plan = plan_accrual_period(root, client_id, today)
    # Record dates before asking Ozon so an interruption cannot hide an older gap.
    pending = _pending_path(folder)
    atomic_write_report(pending, json.dumps([day.isoformat() for day in plan.days]).encode())

    rows = 0
    for done, day in enumerate(plan.days):
        if cancelled():
            return AccrualPeriodResult(folder, plan, done, rows, day, "Загрузка остановлена.")
        progress(day, done, len(plan.days))
        try:
            snapshot = client.fetch_report("accruals", day)
            if cancelled():
                return AccrualPeriodResult(folder, plan, done, rows, day, "Загрузка остановлена.")
            save_snapshot(root, client_id, snapshot)
        except SellerPriceError as error:
            return AccrualPeriodResult(folder, plan, done, rows, day, str(error))
        except OSError:
            return AccrualPeriodResult(folder, plan, done, rows, day, "Не удалось сохранить начисления.")
        except Exception:
            return AccrualPeriodResult(folder, plan, done, rows, day, "Не удалось обработать ответ Ozon.")
        rows += snapshot.rows

    try:
        pending.unlink(missing_ok=True)
    except OSError:
        # Successfully saved dates will be recognized even if the marker remains.
        pass
    return AccrualPeriodResult(folder, plan, len(plan.days), rows)

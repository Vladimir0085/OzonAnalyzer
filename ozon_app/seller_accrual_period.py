from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from time import sleep
from typing import TypeVar

from .marketplace_journal import OZON_API, record
from .seller_prices import SellerConnectionError, SellerPriceError, SellerRateLimitError
from .seller_reports import (
    _ACCRUALS_DAY, _BUYOUTS, _MOSCOW, REPORT_NAMES, SellerReportSnapshot, SellerReportsClient,
    account_folder, atomic_write_report, save_snapshot,
)

_RETRY_DELAYS = (2, 4, 8)
# Ozon's marketplace-buyout method is heavily rate-limited: after one request
# the next one may be asked to wait a minute or more. Keep its retries inside
# the same background operation instead of requiring the user to click again.
_BUYOUT_RETRY_DELAYS = (2, 4, 8, 16, 32, 60, 120)
_T = TypeVar("_T")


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
    reused: int = 0
    empty: int = 0
    rate_limit_waits: int = 0
    max_rate_limit_wait: int = 0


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


def plan_accrual_period(root: Path, client_id: str, today: date, *, kind: str = "accruals",
                        confirmed: set[date] | None = None) -> AccrualPlan:
    folder = account_folder(root, client_id)
    current_start = today.replace(day=1)
    previous_end = current_start - timedelta(days=1)
    previous_start = previous_end.replace(day=1)
    current = tuple(_days_between(current_start, today))
    confirmed = confirmed or set()
    previous_missing = tuple(day for day in _days_between(previous_start, previous_end)
                             if day not in confirmed and read_day_snapshot(folder, day, kind, closed=True) is None)
    older_missing = tuple(day for day in sorted(_pending_days(folder, kind))
                          if day < previous_start and day not in confirmed
                          and read_day_snapshot(folder, day, kind, closed=True) is None)
    return AccrualPlan(current, previous_missing, older_missing)


def _pause(seconds: int, cancelled: Callable[[], bool]) -> None:
    for _ in range(seconds * 4):
        if cancelled():
            raise SellerPriceError("Загрузка остановлена.")
        sleep(0.25)


def retry_ozon_request(
    fetch: Callable[[], _T], *,
    waiting: Callable[[int], None] = lambda _seconds: None,
    cancelled: Callable[[], bool] = lambda: False,
    retry_connection: bool = True,
    delays: tuple[int, ...] | None = None,
    on_retry: Callable[[Exception, int], None] | None = None,
) -> _T:
    schedule = tuple(delays) if delays is not None else _RETRY_DELAYS
    for attempt in range(len(schedule) + 1):
        if cancelled():
            raise SellerPriceError("Загрузка остановлена.")
        try:
            return fetch()
        except (SellerRateLimitError, SellerConnectionError) as error:
            limited = isinstance(error, SellerRateLimitError)
            if attempt == len(schedule) or (not limited and not retry_connection):
                raise
            delay = max((error.retry_after or 0) if limited else 0, schedule[attempt])
            if on_retry is not None:
                on_retry(error, delay)
            waiting(delay)
            _pause(delay, cancelled)
    raise AssertionError("All attempts should have returned or raised")


def fetch_report_with_retry(
    client: SellerReportsClient, kind: str, day: date, *,
    waiting: Callable[[date, int], None] = lambda _day, _seconds: None,
    cancelled: Callable[[], bool] = lambda: False,
    delays: tuple[int, ...] | None = None,
    on_retry: Callable[[Exception, int], None] | None = None,
) -> SellerReportSnapshot:
    return retry_ozon_request(
        lambda: client.fetch_report(kind, day),
        waiting=lambda delay: waiting(day, delay), cancelled=cancelled,
        retry_connection=kind in ("accruals", "buyouts"),
        delays=delays, on_retry=on_retry,
    )


def download_accrual_period(
    client: SellerReportsClient,
    root: Path,
    client_id: str,
    today: date,
    *,
    progress: Callable[[date, int, int], None] = lambda _day, _done, _total: None,
    waiting: Callable[[date, int], None] = lambda _day, _seconds: None,
    cancelled: Callable[[], bool] = lambda: False,
    kind: str = "accruals",
    current_first: bool = False,
    confirmed: set[date] | None = None,
    journal_db=None,
) -> AccrualPeriodResult:
    folder = account_folder(root, client_id)
    plan = plan_accrual_period(root, client_id, today, kind=kind, confirmed=confirmed)
    # Record dates before asking Ozon so an interruption cannot hide an older gap.
    pending = _pending_path(folder, kind)
    resuming = _pending_days(folder, kind)
    ordered = plan.current + plan.older_missing + plan.previous_missing if current_first else plan.days
    if confirmed:
        ordered = tuple(day for day in ordered if day not in confirmed)
    reused = 0
    if kind == "buyouts":
        # A successful report saved after the day ended also proves a day with no buyouts was checked.
        checked = {day for day in ordered
                   if day < today and read_day_snapshot(folder, day, kind, closed=True) is not None}
        ordered = tuple(day for day in ordered if day not in checked)
        reused = len(checked)
    atomic_write_report(pending, json.dumps([day.isoformat() for day in ordered]).encode())
    saved = rows = empty = rate_limit_waits = max_rate_limit_wait = 0
    learned_cooldown = 0

    def outcome(error=None, failed_day=None, remaining=()):
        if journal_db is not None:
            status = ("cancelled" if cancelled() else "partial" if saved and error else
                      "failed" if error else "success" if saved else "skipped")
            summary = f"Сохранено дней: {saved}; строк: {rows}; ранее проверено: {reused}."
            if error is not None:
                summary += f" Остановка на {failed_day:%d.%m.%Y}: {error}"
            record(journal_db, OZON_API, REPORT_NAMES[kind], status, summary,
                   (f"{day:%d.%m.%Y}: отчёт не обновлён." for day in remaining))
        if error is None:
            return AccrualPeriodResult(folder, plan, saved, rows, reused=reused, empty=empty,
                                       rate_limit_waits=rate_limit_waits,
                                       max_rate_limit_wait=max_rate_limit_wait)
        return AccrualPeriodResult(folder, plan, saved, rows, failed_day, error, remaining, reused,
                                   empty=empty, rate_limit_waits=rate_limit_waits,
                                   max_rate_limit_wait=max_rate_limit_wait)

    def observe_retry(error, delay):
        nonlocal learned_cooldown, rate_limit_waits, max_rate_limit_wait
        if kind != "buyouts" or not isinstance(error, SellerRateLimitError):
            return
        rate_limit_waits += 1
        max_rate_limit_wait = max(max_rate_limit_wait, int(delay))
        learned_cooldown = max(learned_cooldown, int(error.retry_after or 0), int(delay))

    for index, day in enumerate(ordered):
        if cancelled():
            return outcome("Загрузка остановлена.", day, ordered[index:])
        if (kind == "accruals" and day < today and day in resuming
                and read_day_snapshot(folder, day, kind, closed=True) is not None):
            reused += 1
            continue
        progress(day, index, len(ordered))
        try:
            if kind == "buyouts" and saved:
                # Ozon's buyout endpoint allows only occasional requests. If
                # it already told us to wait N seconds, wait before the next
                # day instead of wasting a request and getting 429 again.
                pause = max(1, learned_cooldown)
                if learned_cooldown:
                    waiting(day, int(pause))
                _pause(pause, cancelled)
            snapshot = fetch_report_with_retry(
                client, kind, day, waiting=waiting, cancelled=cancelled,
                delays=_BUYOUT_RETRY_DELAYS if kind == "buyouts" else None,
                on_retry=observe_retry if kind == "buyouts" else None,
            )
            if cancelled():
                return outcome("Загрузка остановлена.", day, ordered[index:])
            save_snapshot(root, client_id, snapshot)
        except SellerPriceError as error:
            return outcome(str(error), day, ordered[index:])
        except OSError:
            return outcome("Не удалось сохранить отчёт.", day, ordered[index:])
        except Exception:
            return outcome("Не удалось обработать ответ Ozon.", day, ordered[index:])
        saved += 1
        rows += snapshot.rows
        if journal_db is not None:
            record(journal_db, OZON_API, REPORT_NAMES[kind], "success" if snapshot.rows else "empty",
                   f"{day:%d.%m.%Y}: сохранён отчёт, строк — {snapshot.rows}.")
        if kind == "buyouts" and snapshot.rows == 0:
            empty += 1

    try:
        pending.unlink(missing_ok=True)
    except OSError:
        # Successfully saved dates will be recognized even if the marker remains.
        pass
    return outcome()

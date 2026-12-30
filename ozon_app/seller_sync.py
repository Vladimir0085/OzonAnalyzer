"""Separate user actions for demand monitoring and financial report publication."""
from __future__ import annotations

import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .calculator import calculate_run
from .excel_reader import parse_report
from .marketplace_journal import OZON_API, record
from .order_sync import sync_orders
from .price_monitor_storage import journal_price_result, save_snapshots
from .seller_accrual_period import _days_between, download_accrual_period, read_day_snapshot, retry_ozon_request
from .seller_buyout_completion import BACKGROUND_BUYOUTS_SETTING, manual_buyouts_for_range
from .seller_finance_import import accrual_rows, buyout_rows, encode_finance_source, finance_requirements
from .seller_prices import PRICE_RETRY_DELAYS, SellerPriceClient, SellerPriceError
from .seller_reports import REPORT_NAMES, SellerReportsClient, account_folder

_DAY = timedelta(days=1)


def _sync_volume_steps(db, account, client, cancelled):
    """Save a daily observation for ordered SKUs, keeping earlier scales for the old sales."""
    from .period_ceiling import record_steps

    if not callable(getattr(client, "fetch_volume_steps", None)):
        return
    operation = "Скидки за количество"
    now = datetime.now(timezone(timedelta(hours=3)))
    try:
        with db.read() as con:
            pairs = con.execute("""
                SELECT DISTINCT sku, article FROM ozon_order_lines WHERE client=? AND sku<>''
                  AND article<>'' AND accepted>=?
            """, (account, (now.date() - 90 * _DAY).isoformat())).fetchall()
            seen = {row[0] for row in con.execute("""
                SELECT DISTINCT article FROM ceiling_volume_steps WHERE client=? AND checked_at>=?
            """, (account, now.date().isoformat()))}
        # Do not copy a scale between variants if a product has multiple SKUs.
        articles = Counter(row[1] for row in pairs)
        skus = Counter(str(row[0]) for row in pairs)
        mapping = {str(s): a for s, a in pairs if a not in seen and articles[a] == skus[str(s)] == 1}
        ids = sorted(mapping)
        for start in range(0, len(ids), 30):
            if cancelled():
                return
            batch = ids[start:start + 30]
            reply = client.fetch_volume_steps(batch)
            if cancelled():
                return
            levels = {mapping[sku]: reply[sku] for sku in batch if sku in reply}
            with db.transaction() as con:
                record_steps(con, account, now.isoformat(timespec="seconds"), levels)
            missing = [mapping[sku] for sku in batch if sku not in reply]
            record(db, OZON_API, operation, "partial" if missing else "success",
                   f"Получено настроек для {len(levels)} из {len(batch)} товаров.",
                   [f"{a} — Ozon не подтвердил настройки, сохранена прежняя история." for a in missing])
    except (SellerPriceError, KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        # These settings only refine the price history, never invalidate the order import.
        record(db, OZON_API, operation, "failed", "Сохранена прежняя история скидок. " +
               (str(exc) if isinstance(exc, SellerPriceError) else "Ошибка формата ответа Ozon."))


@dataclass
class OzonSyncResult:
    progress: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    history: list[tuple[int, tuple[int, ...]]] = field(default_factory=list)
    checked_periods: int = 0
    prices: str = ""
    cancelled: bool = False
    incomplete: dict[int, tuple[date, ...]] = field(default_factory=dict)
    completed_buyouts: int = 0
    our_prices_at: float | None = None


def _publish_ranges(first, last, client_id, runs, accounts, *, past=False):
    """Yield uncovered day spans; manually imported and other-account runs own their dates."""
    other_runs = [r for r in runs if accounts.get(r.id) != client_id or (past and r.status == "Готов")]
    if any(not r.period_start or not r.period_end for r in other_runs):
        raise ValueError("У сохранённого отчёта не определён период. Сначала проверьте его в истории.")
    protected = [(date.fromisoformat(r.period_start), date.fromisoformat(r.period_end)) for r in other_runs]
    span = None
    for day in _days_between(first, last):
        if any(start <= day <= end for start, end in protected):
            if span is not None:
                yield span, day - _DAY
                span = None
        elif span is None:
            span = day
    if span is not None:
        yield span, last


def _closed_finance_days(runs, accounts, client_id, current_month: date) -> set[date]:
    """A finished historical report is sufficient coverage even without API day files."""
    days = set()
    for run in runs:
        if run.status != "Готов" or accounts.get(run.id) not in (None, client_id):
            continue
        if run.period_start and run.period_end:
            first = date.fromisoformat(run.period_start)
            last = min(date.fromisoformat(run.period_end), current_month - _DAY)
            days.update(_days_between(first, last))
    return days


def refresh_finance_history(service, client, client_id, folder, *, today, months, unavailable, notify, result,
                            cancelled=lambda: False, allow_incomplete=False, draft_only=False):
    database = service.db
    runs = database.list_runs()
    owners = database.api_accounts_by_run()
    own_runs = [run for run in runs if owners.get(run.id) == client_id]
    products = database.product_map(active_only=False)
    product_by_folded = {article.casefold(): article for article in products}
    rates = database.tax_rate_schedule()
    for first, last in months:
        if cancelled():
            return
        period = f"{first:%d.%m.%Y}–{last:%d.%m.%Y}"
        try:
            ranges = list(_publish_ranges(first, last, client_id, runs, owners, past=last < today.replace(day=1)))
            if not ranges:
                result.progress.append(f"История за {period}: сохранённый отчёт оставлен.")
            for start, end in ranges:
                if cancelled():
                    return
                period = f"{start:%d.%m.%Y}–{end:%d.%m.%Y}"
                notify(f"Проверяем начисления и выкупы за {period}…")
                accruals, buyouts = [], []
                pending = []
                manual_days, manual_rows, manual_notes = manual_buyouts_for_range(service, own_runs, client_id, start, end)
                for day in _days_between(start, end):
                    def ready(kind):
                        return None if day in unavailable.get(kind, ()) else read_day_snapshot(
                            folder, day, kind, closed=day.replace(day=1) != today.replace(day=1),
                        )
                    accrual = ready("accruals")
                    if accrual is None:
                        raise SellerPriceError(f"Не загружены начисления за {day:%d.%m.%Y}. Прежний расчёт сохранён.")
                    accruals.append(accrual)
                    if day in manual_days:
                        continue
                    buyout = ready("buyouts")
                    if buyout is None:
                        pending.append(day)
                    else:
                        buyouts.append(buyout)
                if draft_only and not pending:
                    continue
                if pending and not allow_incomplete:
                    raise SellerPriceError(f"Не проверены выкупы за {pending[0]:%d.%m.%Y}. Прежний расчёт сохранён.")
                verified = [run for run in own_runs if not run.incomplete and run.period_start and run.period_end
                            and run.period_start <= end.isoformat() and run.period_end >= start.isoformat()]
                if pending and verified:
                    # Preserve the verified days while still showing a draft for new, non-overlapping days.
                    uncovered = list(_publish_ranges(start, end, client_id, verified, {}))
                    if uncovered:
                        refresh_finance_history(service, client, client_id, folder, today=today, months=uncovered,
                                                unavailable=unavailable, notify=notify, result=result,
                                                cancelled=cancelled, allow_incomplete=True, draft_only=draft_only)
                    else:
                        result.progress.append(f"История за {period}: сохранённый полный отчёт оставлен.")
                    continue
                skus, postings = finance_requirements(accruals)
                items = {
                    sku: (product_by_folded.get(article.casefold(), article), name)
                    for sku, (article, name) in retry_ozon_request(
                        lambda: client.fetch_sku_products(sorted(skus)), cancelled=cancelled,
                        waiting=lambda seconds: notify(f"Товары для расчёта за {period}: повторим через {seconds} сек."),
                    ).items()
                } if skus else {}
                detailed = retry_ozon_request(
                    lambda: client.fetch_posting_details(sorted(postings)), cancelled=cancelled,
                    waiting=lambda seconds: notify(f"Детализация за {period}: повторим через {seconds} сек."),
                ) if postings else []
                basename = f"{start:%Y-%m-%d}_{end:%Y-%m-%d}"
                accrual_name, buyout_name = f"Начисления_API_{basename}.json", f"Выкупы_API_{basename}.json"
                posted = accrual_rows(accruals, items, detailed, accrual_name)
                bought = buyout_rows(buyouts, buyout_name) + manual_rows
                bought.sort(key=lambda row: (row.sale_date, row.shipment, row.sku, row.raw_article))
                for row in bought:
                    row.raw_article = product_by_folded.get(row.raw_article.casefold(), row.raw_article)
                unknown = sorted(({r.article for r in posted if r.article} | {r.raw_article for r in bought}) - products.keys())
                if unknown:
                    raise SellerPriceError("В «Справочнике цен» нет артикулов: " + ", ".join(unknown[:8]) +
                                           ". Добавьте их для расчёта периода.")
                with tempfile.TemporaryDirectory(prefix="ozon-finance-", dir=folder) as staging:
                    paths = [Path(staging) / accrual_name, Path(staging) / buyout_name]
                    paths[0].write_bytes(encode_finance_source(client_id, "accruals", start, end, posted))
                    paths[1].write_bytes(encode_finance_source(client_id, "buyouts", start, end, bought,
                                                               pending=pending, manual=manual_days, notes=manual_notes))
                    sources = [parse_report(path) for path in paths]
                    calculation = calculate_run(sources, products, rates)
                    if cancelled():
                        return
                    stored = service._store_source_files(sources)
                    run_id, replaced = database.save_api_run(calculation, stored, client_id)
                saved_pending = database.load_calculation(run_id).pending_buyout_days
                if pending and not saved_pending:
                    result.progress.append(f"История за {period}: сохранённый полный отчёт оставлен.")
                    continue
                for old_id in replaced:
                    result.incomplete.pop(old_id, None)
                result.history.append((run_id, replaced))
                if saved_pending:
                    result.incomplete[run_id] = saved_pending
                else:
                    result.checked_periods += 1
                    if any(run.id in replaced and run.incomplete for run in own_runs):
                        result.completed_buyouts += 1
                        result.progress.append(f"Выкупы за {period} подтверждены. Отчёт пересчитан.")
        except (SellerPriceError, ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            if cancelled():
                return
            message = str(error) if isinstance(error, SellerPriceError) else "Не удалось проверить и сохранить расчёт."
            result.errors.append(f"История за {period}: {message}")


def refresh_prices_and_orders(service, credentials, today, notify, *, client=None,
                             cancelled=lambda: False, prices_ready=lambda _status: None):
    result = OzonSyncResult()
    if cancelled():
        result.cancelled = True
        return result
    client = client or SellerReportsClient(credentials, journal_db=service.db)
    account = credentials.client_id
    folder = account_folder(Path(service.paths["exports"]), account)
    notify("Получаем цены продавца и цены на сайте…")
    try:
        def waiting(seconds):
            notify(f"Цены Ozon: повторим запрос через {seconds} сек.")

        def fetch_prices():
            if isinstance(client, SellerPriceClient):
                return client.sync(waiting=waiting, cancelled=cancelled)
            return client.sync()

        reply = retry_ozon_request(
            fetch_prices, cancelled=cancelled, waiting=waiting, delays=PRICE_RETRY_DELAYS,
        )
        if cancelled():
            result.cancelled = True
            journal_price_result(service.db, account, error="Проверка цен остановлена.", status="cancelled")
            return result
        added, changed = save_snapshots(service.db, account, reply.snapshots)
        journal_price_result(service.db, account, reply)
        observed = [datetime.fromisoformat(snapshot.observed_at).timestamp()
                    for snapshot in reply.snapshots if snapshot.prices]
        if observed:
            result.our_prices_at = max(observed)
        count = len(reply.snapshots[0].prices)
        result.prices = f"Цены продавца: {count} арт. · Новых наблюдений: {added} · Изменений: {changed}."
        if not count:
            result.errors.append("Ozon не вернул цены продавца; сохранённые значения оставлены.")
        if reply.site_error:
            result.errors.append("Цены на сайте: " + reply.site_error)
        elif len(reply.snapshots) > 1:
            result.prices += f" Цены на сайте: {len(reply.snapshots[1].prices)} арт."
        prices_ready(result.prices)
    except SellerPriceError as error:
        if cancelled():
            result.cancelled = True
            journal_price_result(service.db, account, error="Проверка цен остановлена.", status="cancelled")
            return result
        result.errors.append("Цены: " + str(error))
        journal_price_result(service.db, account, error=str(error))
    except Exception:
        result.errors.append("Не удалось обновить цены.")
        journal_price_result(service.db, account, error="Не удалось обработать или сохранить цены.")

    if not cancelled():
        sync_orders(service.db, folder, account, client, today, notify, result, cancelled)
        if not cancelled():
            _sync_volume_steps(service.db, account, client, cancelled)
        if not cancelled():
            service.db.refresh_period_prices()
    result.cancelled = cancelled()
    return result


def refresh_financial_reports(service, credentials, today, notify, history_ready=lambda _result: None, *,
                              client=None, cancelled=lambda: False, background_buyouts=None):
    result = OzonSyncResult()
    client = client or SellerReportsClient(credentials, journal_db=service.db)
    root = Path(service.paths["exports"])
    account = credentials.client_id
    folder = account_folder(root, account)
    if background_buyouts is None:
        background_buyouts = service.db.get_setting(BACKGROUND_BUYOUTS_SETTING, "1") == "1"

    def mark_stopped() -> bool:
        if not cancelled():
            return False
        result.cancelled = True
        return True

    if mark_stopped():
        return result
    unavailable = {}
    current = today.replace(day=1)
    previous = (current - _DAY).replace(day=1)
    month_starts = {previous, current}
    owners = service.db.api_accounts_by_run()
    saved_runs = service.db.list_runs()
    historical_days = _closed_finance_days(saved_runs, owners, account, current)

    def months_in_scope():
        return [(start, min((start.replace(day=28) + timedelta(days=4)).replace(day=1) - _DAY, today))
                for start in sorted(month_starts, reverse=True)]

    def publish(*, draft_only=False):
        index = len(result.history)
        error_count = len(result.errors)
        operation = "Обновление истории начислений и выкупов"
        try:
            refresh_finance_history(service, client, account, folder, today=today, months=months_in_scope(),
                                    unavailable=unavailable, notify=notify, result=result, cancelled=cancelled,
                                    allow_incomplete=True, draft_only=draft_only)
        except Exception:
            result.errors.append("Не удалось обновить историю отчётов. Проверьте хранилище.")
        errors = result.errors[error_count:]
        published = len(result.history) - index
        record(service.db, OZON_API, operation,
               "partial" if published and errors else "failed" if errors else "success" if published else "skipped",
               f"Сформировано отчётов: {published}." + (" Промежуточный расчёт." if draft_only else ""),
               errors)
        history_ready(tuple(result.history[index:]))

    for kind in (("accruals", "buyouts") if background_buyouts else ("accruals",)):
        label = REPORT_NAMES[kind]
        try:
            confirmed = historical_days
            if kind == "buyouts":
                owned = [run for run in service.db.list_runs() if owners.get(run.id) == account]
                manual_days, _, _ = manual_buyouts_for_range(service, owned, account, date.min, today)
                confirmed = historical_days | manual_days
            report = download_accrual_period(
                client, root, account, today, kind=kind, current_first=True,
                progress=lambda day, done, total: notify(f"{label} · {day:%d.%m.%Y} · {done + 1} из {total}"),
                waiting=lambda day, seconds: notify(f"{label} · {day:%d.%m.%Y}: повторим запрос через {seconds} сек."),
                cancelled=cancelled,
                confirmed=confirmed,
                journal_db=service.db,
            )
            month_starts.update(day.replace(day=1) for day in report.plan.older_missing)
            unavailable[kind] = set(report.unavailable)
            detail = f"{label}: обновлено дней {report.saved}"
            if kind == "buyouts" and report.empty:
                detail += f", из них подтверждено пустых ответов (выкупов нет): {report.empty}"
            if kind == "buyouts" and report.rate_limit_waits:
                detail += (f"; ожиданий из-за лимита Ozon: {report.rate_limit_waits}, "
                           f"максимальная пауза {report.max_rate_limit_wait} сек")
            result.progress.append(detail + ".")
            if report.reused:
                result.progress.append(f"{label}: использовано ранее скачанных дней {report.reused}.")
            if mark_stopped():
                return result
            if report.failed_on:
                result.errors.append(f"{label} за {report.failed_on:%d.%m.%Y}: {report.error}")
        except SellerPriceError as error:
            result.errors.append(f"{label}: {error}")
            record(service.db, OZON_API, label, "failed", str(error))
            unavailable[kind] = set(_days_between(previous, today))
        except Exception:
            result.errors.append(f"{label}: не удалось выполнить загрузку.")
            record(service.db, OZON_API, label, "failed", "Не удалось обработать ответы или сохранить отчёты.")
            unavailable[kind] = set(_days_between(previous, today))
        if kind == "accruals" and background_buyouts and not mark_stopped():
            publish(draft_only=True)
        if mark_stopped():
            return result

    if not background_buyouts:
        result.progress.append("Фоновая загрузка выкупов отключена в настройках.")
        record(service.db, OZON_API, REPORT_NAMES["buyouts"], "skipped", result.progress[-1])
    publish()
    result.progress = list(dict.fromkeys(result.progress))
    result.errors = list(dict.fromkeys(result.errors))
    mark_stopped()
    return result

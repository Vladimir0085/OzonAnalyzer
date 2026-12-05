"""One refresh of Ozon prices, finance history and FBO/FBS report files."""
from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from .calculator import calculate_run
from .excel_reader import parse_report
from .price_monitor_storage import save_snapshots
from .seller_accrual_period import _days_between, download_accrual_period, read_day_snapshot
from .seller_finance_import import accrual_rows, buyout_rows, encode_finance_source, finance_requirements
from .seller_prices import SellerPriceError
from .seller_reports import REPORT_NAMES, SellerReportsClient, account_folder, atomic_write_report

_DAY = timedelta(days=1)


@dataclass
class OzonSyncResult:
    progress: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    history: list[tuple[int, tuple[int, ...]]] = field(default_factory=list)
    checked_periods: int = 0
    prices: str = ""


def _publish_ranges(first, last, client_id, runs, accounts):
    """Yield uncovered day spans; manually imported and other-account runs own their dates."""
    other_runs = [r for r in runs if accounts.get(r.id) != client_id]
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


def refresh_finance_history(service, client, client_id, folder, *, today, months, unavailable, notify, result):
    database = service.db
    runs = database.list_runs()
    owners = database.api_accounts_by_run()
    products = database.product_map(active_only=False)
    product_by_folded = {article.casefold(): article for article in products}
    rates = database.tax_rate_schedule()
    for first, last in months:
        period = f"{first:%d.%m.%Y}–{last:%d.%m.%Y}"
        try:
            ranges = list(_publish_ranges(first, last, client_id, runs, owners))
            if not ranges:
                result.progress.append(f"История за {period}: сохранённый отчёт оставлен.")
            for start, end in ranges:
                period = f"{start:%d.%m.%Y}–{end:%d.%m.%Y}"
                notify(f"Проверяем начисления и выкупы за {period}…")
                accruals, buyouts = [], []
                for day in _days_between(start, end):
                    def ready(kind):
                        return None if day in unavailable.get(kind, ()) else read_day_snapshot(
                            folder, day, kind, closed=day.replace(day=1) != today.replace(day=1),
                        )
                    accrual, buyout = ready("accruals"), ready("buyouts")
                    if accrual is None or buyout is None:
                        raise SellerPriceError(f"Нет полной загрузки за {day:%d.%m.%Y}. Прежний расчёт сохранён.")
                    accruals.append(accrual)
                    buyouts.append(buyout)
                skus, postings = finance_requirements(accruals)
                items = {
                    sku: (product_by_folded.get(article.casefold(), article), name)
                    for sku, (article, name) in client.fetch_sku_products(sorted(skus)).items()
                } if skus else {}
                detailed = client.fetch_posting_details(sorted(postings)) if postings else []
                basename = f"{start:%Y-%m-%d}_{end:%Y-%m-%d}"
                accrual_name, buyout_name = f"Начисления_API_{basename}.json", f"Выкупы_API_{basename}.json"
                posted = accrual_rows(accruals, items, detailed, accrual_name)
                bought = buyout_rows(buyouts, buyout_name)
                for row in bought:
                    row.raw_article = product_by_folded.get(row.raw_article.casefold(), row.raw_article)
                unknown = sorted(({r.article for r in posted if r.article} | {r.raw_article for r in bought}) - products.keys())
                if unknown:
                    raise SellerPriceError("В «Справочнике цен» нет артикулов: " + ", ".join(unknown[:8]) +
                                           ". Добавьте их для расчёта периода.")
                with tempfile.TemporaryDirectory(prefix="ozon-finance-", dir=folder) as staging:
                    paths = [Path(staging) / accrual_name, Path(staging) / buyout_name]
                    for path, kind, records in zip(paths, ("accruals", "buyouts"), (posted, bought)):
                        path.write_bytes(encode_finance_source(client_id, kind, start, end, records))
                    sources = [parse_report(path) for path in paths]
                    calculation = calculate_run(sources, products, rates)
                    stored = service._store_source_files(sources)
                    run_id, replaced = database.save_api_run(calculation, stored, client_id)
                result.history.append((run_id, replaced))
                result.checked_periods += 1
        except (SellerPriceError, ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            message = str(error) if isinstance(error, SellerPriceError) else "Не удалось проверить и сохранить расчёт."
            result.errors.append(f"История за {period}: {message}")


def refresh_ozon(service, credentials, today, notify, history_ready=lambda _result: None, *, client=None):
    result = OzonSyncResult()
    client = client or SellerReportsClient(credentials)
    root = Path(service.paths["exports"])
    account = credentials.client_id
    folder = account_folder(root, account)
    notify("Получаем цены продавца и цены на сайте…")
    try:
        reply = client.sync()
        added, changed = save_snapshots(service.db, account, reply.snapshots)
        count = len(reply.snapshots[0].prices)
        result.prices = f"Цены продавца: {count} арт. · Новых наблюдений: {added} · Изменений: {changed}."
        if not count:
            result.errors.append("Ozon не вернул цены продавца; сохранённые значения оставлены.")
        if reply.site_error:
            result.errors.append("Цены на сайте: " + reply.site_error)
        elif len(reply.snapshots) > 1:
            result.prices += f" Цены на сайте: {len(reply.snapshots[1].prices)} арт."
    except SellerPriceError as error:
        result.errors.append("Цены: " + str(error))
    except Exception:
        result.errors.append("Не удалось обновить цены.")

    unavailable = {}
    current = today.replace(day=1)
    previous = (current - _DAY).replace(day=1)
    month_starts = {previous, current}
    for kind in ("accruals", "buyouts"):
        label = REPORT_NAMES[kind]
        try:
            report = download_accrual_period(
                client, root, account, today, kind=kind, current_first=True,
                progress=lambda day, done, total: notify(f"{label} · {day:%d.%m.%Y} · {done + 1} из {total}"),
                waiting=lambda day, seconds: notify(f"{label} · {day:%d.%m.%Y}: Ozon ограничил запросы. "
                                                   f"Повторим через {seconds} сек."),
            )
            month_starts.update(day.replace(day=1) for day in report.plan.older_missing)
            unavailable[kind] = set(report.unavailable)
            result.progress.append(f"{label}: обновлено дней {report.saved}.")
            if report.reused:
                result.progress.append(f"{label}: использовано ранее скачанных дней {report.reused}.")
            if report.failed_on:
                result.errors.append(f"{label} за {report.failed_on:%d.%m.%Y}: {report.error}")
        except SellerPriceError as error:
            result.errors.append(f"{label}: {error}")
            unavailable[kind] = set(_days_between(previous, today))
        except Exception:
            result.errors.append(f"{label}: не удалось выполнить загрузку.")
            unavailable[kind] = set(_days_between(previous, today))

    months = [(start, min((start.replace(day=28) + timedelta(days=4)).replace(day=1) - _DAY, today))
              for start in sorted(month_starts, reverse=True)]
    try:
        refresh_finance_history(service, client, account, folder, today=today, months=months, unavailable=unavailable,
                                notify=notify, result=result)
    except Exception:
        result.errors.append("Не удалось обновить историю отчётов. Проверьте хранилище.")
    history_ready(tuple(result.history))

    for kind in ("orders_fbo", "orders_fbs"):
        label = REPORT_NAMES[kind]
        for first, last in months:
            notify(f"{label} · {first:%d.%m.%Y}–{last:%d.%m.%Y}…")
            try:
                snapshot = client.fetch_orders_period(kind, first, last)
                target = folder / "orders-by-month" / first.strftime("%Y-%m") / (kind + ".csv")
                atomic_write_report(target, snapshot.contents)
                result.progress.append(f"{label} за {first:%m.%Y}: {snapshot.rows} строк.")
            except SellerPriceError as error:
                result.errors.append(f"{label} за {first:%m.%Y}: {error}")
            except Exception:
                result.errors.append(f"{label} за {first:%m.%Y}: не удалось сохранить отчёт.")
    return result

from __future__ import annotations

import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from .calculator import build_sku_map, calculate_run
from .excel_reader import REPORT_ACCRUAL, REPORT_REALIZATION, parse_report
from .models import Product
from .seller_accrual_period import _days_between
from .seller_finance_import import API_SHEET_PREFIX, encode_finance_source

BACKGROUND_BUYOUTS_SETTING = "ozon_background_buyouts"


def _dates_text(days):
    first, last = min(days), max(days)
    return first.strftime("%d.%m.%Y") if first == last else f"{first:%d.%m.%Y}–{last:%d.%m.%Y}"


def manual_buyouts_for_range(service, runs, client_id, start, end):
    """Keep a user's decision for the exact dates it covered in later API refreshes."""
    days, rows, notes = set(), [], set()
    for run in runs:
        if not run.period_start or not run.period_end:
            continue
        if run.period_start > end.isoformat() or run.period_end < start.isoformat():
            continue
        for record in service.db.list_source_files(run.id):
            if record["report_type"] != REPORT_REALIZATION or record["sheet_name"] != API_SHEET_PREFIX + client_id:
                continue
            source = parse_report(record["stored_path"])
            verified = {day for day in source.manual_buyout_days if start <= day <= end}
            days.update(verified)
            rows.extend(row for row in source.realization_rows if row.sale_date in verified)
            if verified:
                notes.update(source.buyout_notes)
    return days, rows, notes


def complete_buyouts(service, run_id: int, paths: list[Path] | None = None) -> int:
    """Resolve missing buyouts from Ozon XLSX sources, or explicitly confirm none."""
    if paths is not None and not paths:
        raise ValueError("Не выбраны файлы Excel с выкупами.")
    old = service.db.load_calculation(run_id)
    pending = set(old.pending_buyout_days)
    client_id = service.db.api_accounts_by_run().get(run_id)
    if not client_id or not pending:
        raise ValueError("Этот отчёт уже проверен или не поддерживает дополнение выкупов.")
    start, end = old.period_start, old.period_end
    if start is None or end is None:
        raise ValueError("Период отчёта не найден.")
    recorded = service.db.list_source_files(run_id)
    accrual_record = next((r for r in recorded if r["report_type"] == REPORT_ACCRUAL), None)
    buyout_record = next((r for r in recorded if r["report_type"] == REPORT_REALIZATION), None)
    if not accrual_record or not buyout_record:
        raise ValueError("Не найдены сохранённые данные отчёта.")

    current = parse_report(buyout_record["stored_path"])
    accepted = set()
    manual = set(current.manual_buyout_days)
    notes = set(current.buyout_notes)
    added = []
    if paths is None:
        accepted = pending.copy()
        notes.add("По подтверждению пользователя выкупов не было: " +
                  ", ".join(day.strftime("%d.%m.%Y") for day in sorted(accepted)) + ".")
    else:
        for path in paths:
            if path.suffix.lower() != ".xlsx":
                raise ValueError("Выберите Excel с детализацией выкупов из Ozon Seller.")
            report = parse_report(path)
            if report.report_type != REPORT_REALIZATION or not report.period_start or not report.period_end:
                raise ValueError(f"В файле «{path.name}» не определён период отчёта о выкупах.")
            left, right = max(start, report.period_start), min(end, report.period_end)
            if left > right:
                raise ValueError(f"Период «{path.name}» не пересекается с выбранным отчётом.")
            covered = set(_days_between(left, right))
            if accepted.intersection(covered):
                raise ValueError("Периоды выбранных Excel пересекаются. Выберите один источник для каждой даты.")
            if not covered.intersection(pending):
                raise ValueError(f"Файл «{path.name}» не покрывает неподтверждённые даты.")
            undated = any(row.sale_date is None for row in report.realization_rows)
            if undated and (left != report.period_start or right != report.period_end or not covered <= pending):
                raise ValueError(f"Файл «{path.name}» не содержит дат строк. Нужна детализация с датами или Excel только за непроверенные дни.")
            covered.intersection_update(pending)
            for row in report.realization_rows:
                day = row.sale_date or report.period_end
                if not report.period_start <= day <= report.period_end:
                    raise ValueError(f"В файле «{path.name}» есть строка вне заявленного периода.")
                if day in covered:
                    added.append(replace(row, sale_date=day))
            accepted.update(covered)
            notes.add(f"Excel «{path.name}», учтённый период {_dates_text(covered)}.")

    products = service.db.product_map(active_only=False)
    products.update({
        item.article: Product(item.article, item.name, item.material_cost, item.labor_cost,
                              active=products[item.article].active if item.article in products else False,
                              category=item.category)
        for item in old.products
    })
    by_folded = {key.casefold(): key for key in products}
    known_skus, _ = build_sku_map(parse_report(accrual_record["stored_path"]).accrual_rows, set(products))
    for row in added:
        row.raw_article = by_folded.get(row.raw_article.casefold(), known_skus.get(row.sku, row.raw_article))
    missing = sorted({row.raw_article for row in added if row.raw_article not in products})
    if missing:
        raise ValueError("Сначала добавьте в справочник артикулы: " + ", ".join(missing))
    rows = [row for row in current.realization_rows if row.sale_date not in accepted] + added
    rows.sort(key=lambda row: (row.sale_date, row.shipment, row.sku, row.raw_article))
    with tempfile.TemporaryDirectory(prefix="ozon-buyouts-") as directory:
        accrual_path = Path(directory) / Path(accrual_record["original_name"]).name
        buyout_path = Path(directory) / Path(buyout_record["original_name"]).name
        shutil.copy2(accrual_record["stored_path"], accrual_path)
        buyout_path.write_bytes(encode_finance_source(
            client_id, "buyouts", start, end, rows,
            pending=pending - accepted, manual=manual | accepted, notes=notes,
        ))
        sources = [parse_report(accrual_path), parse_report(buyout_path)]
        calculation = calculate_run(sources, products, old.tax_schedule or old.tax_rate)
        stored = service._store_source_files(sources)
        new_id, _ = service.db.save_api_run(calculation, stored, client_id)
    return new_id

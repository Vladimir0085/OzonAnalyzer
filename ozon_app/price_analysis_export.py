from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .analysis_price_history import AnalysisPrices
from .models import RunCalculation, RunSummary
from .price_analysis import (
    CEILING_PRICE_LABEL, METRICS, PRICE_LABEL, SITE_PRICE_LABEL, build_price_analysis_by_product, with_price_checks,
)


def export_price_analysis(
    destination: str | Path,
    runs: list[RunSummary],
    products: dict[str, str],
    load_calculation: Callable[[int], RunCalculation],
    report_numbers: dict[int, int],
    history: AnalysisPrices | None = None, years: set[int] | None = None,
) -> Path:
    if not products:
        raise ValueError("Выберите товары для выгрузки")

    by_article = build_price_analysis_by_product(runs, set(products), load_calculation, history)
    output = Path(destination).expanduser().resolve()
    with closing(Workbook()) as workbook:
        sheet = workbook.active
        sheet.title = "Анализ цен"
        sheet.append(["Артикул", "Наименование", "№ отчёта", "Период", PRICE_LABEL, CEILING_PRICE_LABEL, *METRICS,
                      SITE_PRICE_LABEL, "Источник предельной цены", "Проверка цены продавца", "Проверка цены сайта"])
        row_number = 2
        for article in sorted(products, key=str.casefold):
            table, _ = with_price_checks(by_article[article], history, article, years)
            rows = [
                (
                    report_numbers.get(point.run_id), point.period, point.price, point.ceiling_price,
                    point.units, point.net_profit, point.profitability, point.site_price, point.source,
                    point.seller_checked or None, point.site_checked or None,
                )
                for point in table
            ] or [(None, "Нет данных за выбранный период")]
            for values in rows:
                sheet.append([article, products[article], *values])
                for column in (1, 2):
                    sheet.cell(row_number, column).data_type = "s"
                row_number += 1

        header_fill = PatternFill("solid", fgColor="224B5A")
        header_font = Font(bold=True, color="FFFFFF")
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        for column, width in enumerate((19, 38, 12, 32, 19, 19, 16, 19, 16, 22, 32, 23, 23), 1):
            sheet.column_dimensions[get_column_letter(column)].width = width
        for row in sheet.iter_rows(min_row=2, min_col=5, max_col=10):
            for index in (0, 1, 3, 5):
                row[index].number_format = "#,##0.00"
            row[4].number_format = "0.00%"
        sheet.row_dimensions[1].height = 32
        sheet.freeze_panes = "C2"
        sheet.auto_filter.ref = sheet.dimensions
        output.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(output)
    return output


def export_order_demand(destination, products, orders, history, years=None):
    """Export the selected demand view; missing quantities remain empty numeric cells."""
    from .order_demand import ORDER_LABEL
    from .order_demand_points import demand_points

    if not products:
        raise ValueError("Выберите товары для выгрузки")
    output = Path(destination).expanduser().resolve()
    with closing(Workbook()) as workbook:
        sheet = workbook.active
        sheet.title = "Заказы по дням"
        sheet.append(["Артикул", "Наименование", "Дата принятия", ORDER_LABEL, "Заказов",
                      "Доставлено, шт.", "Отменено, шт.", "В работе, шт.", "Полнота данных",
                      CEILING_PRICE_LABEL, SITE_PRICE_LABEL, "Проверка продавца", "Проверка сайта"])
        row_number = 1
        for article in sorted(products, key=str.casefold):
            rows, _ = demand_points(orders.days({article}, years), history, orders.account, article)
            for p in rows:
                d = p.demand
                sheet.append([article, products[article], d.day, d.units, d.orders, d.delivered, d.cancelled, d.open,
                              d.coverage, p.ceiling_price, p.site_price, p.seller_checked or None, p.site_checked or None])
                row_number += 1
                for i in (1, 2):
                    sheet.cell(row_number, i).data_type = "s"
                sheet.cell(row_number, 3).number_format = "dd.mm.yyyy"
        for cell, width in zip(sheet[1], (20, 32, 16, 16, 14, 17, 16, 16, 38, 21, 21, 25, 25)):
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="224B5A")
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            sheet.column_dimensions[cell.column_letter].width = width
        sheet.row_dimensions[1].height = 30
        sheet.freeze_panes = "D2"
        sheet.auto_filter.ref = sheet.dimensions
        output.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(output)
    return output

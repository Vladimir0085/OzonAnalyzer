from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import RunCalculation, RunSummary
from .price_analysis import CEILING_PRICE_LABEL, METRICS, PRICE_LABEL, build_price_analysis_by_product


def export_price_analysis(
    destination: str | Path,
    runs: list[RunSummary],
    products: dict[str, str],
    load_calculation: Callable[[int], RunCalculation],
    report_numbers: dict[int, int],
) -> Path:
    if not products:
        raise ValueError("Выберите товары для выгрузки")

    by_article = build_price_analysis_by_product(runs, set(products), load_calculation)
    output = Path(destination).expanduser().resolve()
    with closing(Workbook()) as workbook:
        sheet = workbook.active
        sheet.title = "Анализ цен"
        sheet.append(["Артикул", "Наименование", "№ отчёта", "Период", PRICE_LABEL, CEILING_PRICE_LABEL, *METRICS])
        row_number = 2
        for article in sorted(products, key=str.casefold):
            rows = [
                (
                    report_numbers.get(point.run_id), point.period, point.price, point.ceiling_price,
                    point.units, point.net_profit, point.profitability,
                )
                for point in by_article[article]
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
        for column, width in enumerate((19, 38, 12, 32, 19, 19, 16, 19, 16), 1):
            sheet.column_dimensions[get_column_letter(column)].width = width
        for row in sheet.iter_rows(min_row=2, min_col=5, max_col=9):
            for index in (0, 1, 3):
                row[index].number_format = "#,##0.00"
            row[4].number_format = "0.00%"
        sheet.row_dimensions[1].height = 32
        sheet.freeze_panes = "C2"
        sheet.auto_filter.ref = sheet.dimensions
        output.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(output)
    return output

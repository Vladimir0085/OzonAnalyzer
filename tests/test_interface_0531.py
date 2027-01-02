"""Interface changes of 0.5.31 on synthetic data only."""

from __future__ import annotations

import os
import tempfile
import tkinter as tk
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from ozon_app.calculator import calculate_scenario
from ozon_app.cost_catalog_tab import (
    SHOW_SKIPPED_ROWS_TEXT,
    catalog_positions_without_full_cost,
    cost_catalog_warning_text,
    rows_without_full_cost,
)
from ozon_app.display_labels import NO_COST_TEXT, NO_SALES_TEXT, profitability_label
from ozon_app.display_modes import (
    EXPANDED_DETACH_TEXT,
    EXPANDED_FULLSCREEN_TEXT,
    NORMAL_DETACH_TEXT,
    NORMAL_FULLSCREEN_TEXT,
    LaptopFriendlyOZPriceAnalyzerApp,
)
from ozon_app.exporter import export_calculation
from ozon_app.help_content import (
    CATEGORY_CARD_HELP,
    OVERVIEW_CARD_HELP,
    OVERVIEW_HELP_CONTENT,
    REPORTS_HELP_CONTENT,
    REVENUE_SHARE_CARD_HELP,
    card_tooltip_text,
    help_plain_text,
)
from ozon_app.models import Product, ProductResult, RunCalculation, RunSummary
from ozon_app.report_totals import (
    POINTS_CARD_TITLE,
    ReportTotalsOZPriceAnalyzerApp,
    report_total_profitability_text,
)
from ozon_app.service import AppService
from ozon_app.ui import (
    _result_values,
    _scenario_values,
    filter_product_results,
    report_name_is_custom,
    run_full_display,
    run_header_display,
    run_tooltip_text,
)
from ozon_app.ui_containers import wrapped_positions
from tests.test_calculation_etalon import (
    AUGUST_ROWS,
    JULY_ROWS,
    PRODUCTS,
    TAX_SCHEDULE,
    _write_accrual_report,
)


PROFITABILITY_INDEX = 9  # «Доходность» in OVERVIEW_COLUMN_SPECS
SCENARIO_PROFITABILITY_INDEX = 8  # «Доходность» in SCENARIO_COLUMN_SPECS


def _run(run_id: int, name: str, start: str | None, end: str | None) -> RunSummary:
    return RunSummary(
        id=run_id,
        created_at="2026-09-01T10:00:00",
        period_start=start,
        period_end=end,
        source_count=1,
        units=0,
        revenue=0,
        net_profit=0,
        unallocated_total=0,
        status="OK",
        report_name=name,
    )


def _result(article: str, *, units: float, total_cost: float, revenue: float, result: float) -> ProductResult:
    return ProductResult(
        article=article,
        name=f"Товар {article}",
        material_cost=total_cost,
        labor_cost=0,
        units=units,
        revenue_no_points=revenue,
        financial_result=result,
        tax_override=0,
    )


class WrappingToolbarTests(unittest.TestCase):
    def test_right_aligned_rows_end_at_the_toolbar_edge(self) -> None:
        sizes = [(300, 30), (200, 30), (150, 30), (130, 30)]
        positions, height = wrapped_positions(sizes, 1000, align_right=True)
        self.assertEqual(height, 30)
        self.assertEqual({y for _x, y in positions}, {0})
        last_x, _ = positions[-1]
        self.assertEqual(last_x + sizes[-1][0], 1000)
        # Order is kept: «О программе» stays right of «Экспорт в Excel».
        self.assertEqual([x for x, _y in positions], sorted(x for x, _y in positions))

    def test_right_aligned_groups_wrap_without_clipping(self) -> None:
        sizes = [(300, 30), (200, 30), (150, 30), (130, 30)]
        for width in (320, 460, 700):
            with self.subTest(width=width):
                positions, height = wrapped_positions(sizes, width, align_right=True)
                self.assertGreater(height, 30)
                for (x, y), (group_width, group_height) in zip(positions, sizes):
                    self.assertGreaterEqual(x, 0)
                    self.assertLessEqual(x + group_width, width)
                    self.assertLessEqual(y + group_height, height)

    def test_left_alignment_is_unchanged_by_default(self) -> None:
        positions, _height = wrapped_positions([(100, 20), (100, 20)], 500)
        self.assertEqual(positions, [(0, 0), (108, 0)])


class ReportListLabelTests(unittest.TestCase):
    def test_generated_name_is_shown_as_compact_period(self) -> None:
        run = _run(7, "Отчет Ozon за 01.08.2026–31.08.2026", "2026-08-01", "2026-08-31")
        self.assertFalse(report_name_is_custom(run))
        self.assertEqual(run_header_display(4, run), "№4 · 01.08–31.08.2026")

    def test_legacy_generated_name_is_not_custom(self) -> None:
        run = _run(7, "Отчет Ozon #7", "2026-08-01", "2026-08-31")
        self.assertFalse(report_name_is_custom(run))
        self.assertEqual(run_header_display(4, run), "№4 · 01.08–31.08.2026")

    def test_renamed_report_keeps_its_name(self) -> None:
        run = _run(7, "Август — проверено", "2026-08-01", "2026-08-31")
        self.assertTrue(report_name_is_custom(run))
        self.assertEqual(run_header_display(4, run), "№4 · Август — проверено")

    def test_period_across_years_and_missing_period(self) -> None:
        crossing = _run(3, "Отчет Ozon за 16.12.2025–15.01.2026", "2025-12-16", "2026-01-15")
        self.assertEqual(run_header_display(1, crossing), "№1 · 16.12.2025–15.01.2026")
        missing = _run(5, "Отчет Ozon без периода", None, None)
        self.assertEqual(run_header_display(2, missing), "№2 · Период не определен")

    def test_tooltip_and_comparison_list_keep_the_full_name(self) -> None:
        run = _run(7, "Отчет Ozon за 01.08.2026–31.08.2026", "2026-08-01", "2026-08-31")
        self.assertEqual(
            run_tooltip_text(4, run),
            "Отчет №4: Отчет Ozon за 01.08.2026–31.08.2026\nПериод: 01.08.2026–31.08.2026",
        )
        self.assertEqual(
            run_full_display(4, run),
            "№4 · Отчет Ozon за 01.08.2026–31.08.2026 · 01.08.2026–31.08.2026",
        )


class ProfitabilityLabelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.normal = _result("A", units=2, total_cost=100, revenue=500, result=400)
        self.no_sales = _result("B", units=0, total_cost=100, revenue=0, result=-35)
        self.no_cost = _result("C", units=1, total_cost=0, revenue=800, result=730)
        self.returned = _result("D", units=-1, total_cost=200, revenue=-450, result=-495)

    def test_wb_rule(self) -> None:
        self.assertEqual(profitability_label(0, 100), NO_SALES_TEXT)
        self.assertEqual(profitability_label(-1, -200), NO_SALES_TEXT)
        self.assertEqual(profitability_label(1, 0), NO_COST_TEXT)
        self.assertIsNone(profitability_label(1, 100))

    def test_overview_table_labels_replace_zero_percent_only_in_text(self) -> None:
        self.assertEqual(_result_values(self.normal, 0.04)[PROFITABILITY_INDEX], "100.00%")
        self.assertEqual(_result_values(self.no_sales, 0.04)[PROFITABILITY_INDEX], NO_SALES_TEXT)
        self.assertEqual(_result_values(self.no_cost, 0.04)[PROFITABILITY_INDEX], NO_COST_TEXT)
        self.assertEqual(_result_values(self.returned, 0.04)[PROFITABILITY_INDEX], NO_SALES_TEXT)
        # The numbers behind the labels are untouched.
        self.assertEqual(self.no_sales.profitability(0.04), 0.0)
        self.assertEqual(self.no_cost.profitability(0.04), 0.0)
        self.assertAlmostEqual(self.returned.profitability(0.04), 1.475)

    def test_scenario_table_labels(self) -> None:
        values = {
            result.article: _scenario_values(calculate_scenario(result, 0.04))[SCENARIO_PROFITABILITY_INDEX]
            for result in (self.normal, self.no_sales, self.no_cost, self.returned)
        }
        self.assertEqual(values["B"], NO_SALES_TEXT)
        self.assertEqual(values["C"], NO_COST_TEXT)
        self.assertEqual(values["D"], NO_SALES_TEXT)
        self.assertTrue(values["A"].endswith("%"))

    def test_sorting_by_profitability_uses_the_same_numbers(self) -> None:
        rows = [self.normal, self.no_sales, self.no_cost, self.returned]
        for descending in (False, True):
            with self.subTest(descending=descending):
                expected = sorted(
                    rows,
                    key=lambda row: (row.profitability(0.04), row.article.casefold()),
                    reverse=descending,
                )
                actual = filter_product_results(
                    rows, 0.04, sort_metric="Доходность", descending=descending
                )
                self.assertEqual([row.article for row in actual], [row.article for row in expected])

    def test_report_total_profitability_card(self) -> None:
        def calculation(products) -> RunCalculation:
            return RunCalculation(
                run_id=1,
                period_start=date(2026, 8, 1),
                period_end=date(2026, 8, 31),
                tax_rate=0.04,
                products=products,
                unallocated_total=100,
                unallocated={},
                accrual_stats={},
            )

        self.assertEqual(report_total_profitability_text(calculation([self.no_sales])), NO_SALES_TEXT)
        self.assertEqual(report_total_profitability_text(calculation([self.no_cost])), NO_COST_TEXT)
        self.assertEqual(report_total_profitability_text(calculation([self.normal])), "150.00%")


class ExportLabelTests(unittest.TestCase):
    def test_profitability_cells_show_labels_and_keep_the_formula(self) -> None:
        calculation = RunCalculation(
            run_id=1,
            period_start=date(2026, 8, 1),
            period_end=date(2026, 8, 31),
            tax_rate=0.04,
            products=[
                _result("A", units=2, total_cost=100, revenue=500, result=400),
                _result("B", units=0, total_cost=100, revenue=0, result=-35),
            ],
            unallocated_total=0,
            unallocated={},
            accrual_stats={},
        )
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"OZON_APP_DATA": directory}):
                path = export_calculation(calculation, Path(directory) / "report.xlsx")
            workbook = load_workbook(path)
            sheet = workbook["КонсОтчет"]
            self.assertEqual(
                sheet["I8"].value,
                '=IF(Q8<=0,"Нет продаж",IF(C8<=0,"Нет себестоимости",IFERROR(J8/C8,0)))',
            )
            self.assertEqual(
                sheet["AO9"].value,
                '=IF(Q9<=0,"Нет продаж",IF(C9<=0,"Нет себестоимости",'
                'IF(OR(Q9=0,AN9=""),"",IFERROR(AY9/C9,0))))',
            )
            self.assertEqual(sheet["Q9"].value, 0)
            workbook.close()


class HelpAndCardTextTests(unittest.TestCase):
    def test_every_card_tooltip_formula_is_printed_in_help(self) -> None:
        text = help_plain_text(OVERVIEW_HELP_CONTENT)
        for group in (OVERVIEW_CARD_HELP, REVENUE_SHARE_CARD_HELP, CATEGORY_CARD_HELP):
            for key, card_help in group.items():
                with self.subTest(card=key):
                    formulas, _note = card_help
                    self.assertTrue(formulas)
                    for formula in formulas:
                        self.assertIn(formula, text)
                        self.assertIn(formula, card_tooltip_text(card_help))

    def test_help_describes_labels_points_income_and_short_report_names(self) -> None:
        text = help_plain_text(OVERVIEW_HELP_CONTENT)
        self.assertNotIn("показывает 0,00%", text)
        self.assertIn("«Нет продаж»", text)
        self.assertIn("«Нет себестоимости»", text)
        self.assertIn("не меняет порядок строк", text)
        self.assertIn("Баллы Ozon (доход)", text)
        self.assertIn("доход продавца, а не расход", text)
        self.assertIn("«№4 · 01.08–31.08.2026»", text)
        self.assertIn("Наведите указатель на любую карточку", text)
        self.assertIn("нажмите F2", text)
        self.assertIn("нажмите Enter", text)
        self.assertIn("Показать пропущенные строки", help_plain_text(REPORTS_HELP_CONTENT))

    def test_points_card_title(self) -> None:
        self.assertEqual(POINTS_CARD_TITLE, "Баллы Ozon (доход)")


class CostCatalogWarningTests(unittest.TestCase):
    def test_zero_cost_positions_are_listed(self) -> None:
        products = [Product("A", "Кружка", 600, 400), Product("C", "Набор", 0, 0)]
        self.assertEqual(
            catalog_positions_without_full_cost(products),
            ["Артикул C «Набор»: полная себестоимость 0 ₽"],
        )
        self.assertEqual(catalog_positions_without_full_cost(products[:1]), [])

    def test_rows_without_full_cost_are_found_in_rejected_xlsx(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Справочник.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["Артикул", "Наименование", "Полная себестоимость, руб.", "Трудозатраты, руб."])
            sheet.append(["A", "Кружка", 1000, 400])
            sheet.append(["B", "Ваза", None, 100])
            sheet.append([None, None, None, None])
            sheet.append(["C", "Набор", "", None])
            workbook.save(path)
            workbook.close()
            self.assertEqual(
                rows_without_full_cost(path),
                [
                    "Строка 3, артикул B: не заполнена полная себестоимость",
                    "Строка 5, артикул C: не заполнена полная себестоимость",
                ],
            )

    def test_warning_text_only_when_rows_are_missing(self) -> None:
        self.assertEqual(cost_catalog_warning_text([], []), "")
        text = cost_catalog_warning_text(["x"], ["y", "z"], "Справочник.xlsx")
        self.assertIn("«Справочник.xlsx» не загружен", text)
        self.assertIn("строк без полной себестоимости — 2", text)
        self.assertIn("Позиций с полной себестоимостью 0 ₽: 1", text)


class InterfaceTkTests(unittest.TestCase):
    """Real Tk geometry; runs on Windows CI and under Xvfb, skipped without a display."""

    def test_collected_prices_combines_history_filters_and_refreshes_wb(self):
        from datetime import datetime, timezone
        from ozon_app import browser_prices, wb_prices
        from tests.test_browser_prices import report

        tab = self.app.collected_prices_tab
        self.assertEqual(self.app.cost_catalog_tabs.tab(tab, 'text'), 'Собранные цены конкурентов')
        browser_prices.import_manual(self.app.db, report('manual', title='История карточки Ozon'))
        url = 'https://www.wildberries.ru/catalog/26717167/detail.aspx'
        wb_prices.save_card(self.app.db, 'A', url, 'Конкурент WB', 3)
        with self.app.db.transaction() as con:
            con.execute("INSERT INTO wb_price_observations(nm_id,checked_at,price_kopecks,source) VALUES(?,?,?,?)",
                        ('26717167', '2026-12-03', 34600, 'файл'))
        tab.refresh()
        def values():
            return [tab.tree.item(iid, 'values') for iid in tab.tree.get_children()]
        self.assertEqual([row[1] for row in values()], ['Ozon', 'WB'])
        tab.platform.set('WB')
        self.assertEqual([(r[9], r[15]) for r in values()], [('—', 'Устарела')])
        tab.search.set('26717167')
        old_signature = tab._last_observation
        wb_prices.record_price(self.app.db, '26717167', 34200, regular_kopecks=35300,
                               checked_at=datetime.now(timezone.utc).isoformat(), source='Chrome WB')
        self.app.notebook.select(self.app.cost_catalog_tab)
        self.app.cost_catalog_tabs.select(tab)
        tab.after_cancel(tab._timer)
        tab._last_observation = old_signature
        tab._poll()
        self.assertEqual(len(values()), 2)
        self.assertEqual((values()[0][10], values()[0][14], values()[0][15]), ('114,00 ₽', 'Chrome WB', 'Актуальна'))
        wb_prices.save_card(self.app.db, 'B', url, 'Та же карточка WB', 4)
        tab.refresh()
        self.assertEqual(len(values()), 2)
        self.assertIn('B ×4', values()[0][3])
        self.assertEqual(values()[0][10], '—')
        tab.search.set('')
        tab.platform.set('Ozon')
        self.assertEqual([row[1] for row in values()], ['Ozon'])

    @classmethod
    def setUpClass(cls) -> None:
        try:
            probe = tk.Tk()
        except tk.TclError as exc:
            if "no display name" in str(exc) or "couldn't connect to display" in str(exc):
                raise unittest.SkipTest(f"Tk display is unavailable: {exc}") from exc
            raise
        probe.destroy()

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        env_patch = patch.dict(os.environ, {"OZON_APP_DATA": str(root / "app")})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        service = AppService(root / "data")
        for product in PRODUCTS:
            service.db.save_product(product, source="Тест")
        service.db.replace_tax_rates(TAX_SCHEDULE)
        july = root / "Отчет по начислениям_01.07.2026-31.07.2026.xlsx"
        august = root / "Отчет по начислениям_01.08.2026-31.08.2026.xlsx"
        _write_accrual_report(july, JULY_ROWS)
        _write_accrual_report(august, AUGUST_ROWS)
        service.complete_import_batch(service.prepare_import([july, august]).sessions)
        self.july_id, self.august_id = [run.id for run in service.db.list_runs()]
        service.db.rename_run(self.july_id, "Июль — проверено")

        self.callback_errors: list[tuple[object, ...]] = []
        error_patch = patch(
            "tkinter.Tk.report_callback_exception",
            side_effect=lambda *error: self.callback_errors.append(error),
        )
        error_patch.start()
        self.addCleanup(error_patch.stop)
        initialize_tk = tk.Tk.__init__

        def initialize_at_test_dpi(tk_root, *args, **kwargs):
            initialize_tk(tk_root, *args, **kwargs)
            tk_root.tk.call("tk", "scaling", 96 / 72)

        with patch("tkinter.Tk.__init__", initialize_at_test_dpi), patch.object(
            LaptopFriendlyOZPriceAnalyzerApp, "_maximize_on_small_screen", lambda self: None
        ):
            self.app = ReportTotalsOZPriceAnalyzerApp(service)
        self.addCleanup(self.app.destroy)
        # UI tests are isolated from the real saved Seller key. Otherwise
        # account_id points to the live cabinet and ignores the test snapshots.
        self.app.price_monitor.credentials = None
        self.app.minsize(1, 1)
        self.app.maxsize(2200, 1400)
        self.app._base_tk_scaling = 96 / 72
        self.app._apply_ui_scale(1.0)

    def settle(self) -> None:
        for _ in range(4):
            self.app.update_idletasks()
            self.app.update()
        self.assertEqual(self.callback_errors, [])

    def test_order_view_displays_a_pending_order_without_a_zero_result(self) -> None:
        from time import monotonic, sleep
        from ozon_app.order_sync import import_orders
        from ozon_app.seller_prices import SellerCredentials
        from tests.test_order_cohorts import contents, row

        db = self.app.service.db
        file = self.app.service.paths["exports"] / "test-orders.csv"
        file.write_bytes(contents(row("demo-1", "2026-12-02", "Доставляется")))
        import_orders(db, "101", None, [file])
        self.app.price_monitor.credentials = SellerCredentials("101", "TEST")
        tab = self.app.price_analysis_tab
        tab.open_order_analysis()
        window = tab.order_window
        self.addCleanup(window.destroy)
        deadline = monotonic() + 8
        while window.busy and monotonic() < deadline:
            self.app.update()
            sleep(.02)
        self.assertFalse(window.busy)
        tree = window.tables["summary"][1]
        self.assertEqual(len(tree.get_children()), 1)
        self.assertEqual(tree.set(tree.get_children()[0], "direct"), "—")
        window.view.set("lines")
        window.draw()
        tree = window.tables["lines"][1]
        self.assertEqual(tree.set(tree.get_children()[0], "posting"), "demo-1")
        self.assertEqual(tree.set(tree.get_children()[0], "reason"), "Ожидаем начисления")
        self.assertEqual(self.callback_errors, [])

    def test_competitor_impact_window_opens_and_states_data_requirement(self):
        self.app.notebook.select(self.app.price_analysis_tab)
        self.settle()
        tab = self.app.price_analysis_tab
        tab.open_competitor_impact()
        self.settle()
        window = tab.impact_window
        self.addCleanup(window.destroy)
        self.assertTrue(window.winfo_exists())
        self.assertIn("не менее 14 закрытых", window.note.get())
        self.assertIn("не доказательство причинности", window.note.get())
        self.assertIn("Товаров в отчёте", window.note.get())

    def test_price_ladder_profitability_uses_planned_average_price(self):
        from datetime import datetime
        from ozon_app.price_ladder import save_override, clear_overrides
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot
        from ozon_app.overview_current import current_overview_metrics, planned_overview_metrics
        from ozon_app.ui import _result_values

        tab = self.app.price_ladder_tab
        calculation = self.app._active_report_calculation()
        result = next(p for p in calculation.products if p.units > 0 and p.cost_sold > 0 and p.ceiling_price)
        current_ceiling = result.ceiling_price * 1.2
        save_snapshots(self.app.db, '101', (
            PriceSnapshot('seller', datetime.now().astimezone().isoformat(), {result.article: round(current_ceiling * 100)}),
        ))
        tab.refresh(stamp=False)
        no_sales = next(p for p in calculation.products if p.units == 0)
        self.assertEqual(tab.profitability_by_article[no_sales.article][0], "Н/П")
        self.assertEqual(tab.profitability_by_article[no_sales.article][1], "Н/П")
        self.assertEqual(tab.profitability_by_article[result.article][0],
                         _result_values(result, calculation.tax_rate)[9])
        metrics = current_overview_metrics(result, calculation.tax_rate, current_ceiling)
        self.assertAlmostEqual(tab.current_average_by_article[result.article], metrics.average_price)
        # Без НПЦ плановый расчёт использует текущую цену API и совпадает с базовой оценкой.
        self.assertEqual(tab.profitability_by_article[result.article][1],
                         f"{metrics.profitability * 100:,.2f}%".replace(",", " "))
        from ozon_app.price_ladder_ui import LADDER_COLUMN_SPECS
        shown = dict(zip((column for column, _heading, _width in LADDER_COLUMN_SPECS),
                         tab.tree.item(str(next(i for i, r in enumerate(tab.rows) if r.article == result.article)), "values")))
        self.assertEqual(shown["current_average_price"], f"{metrics.average_price:.2f}".replace(".", ","))
        self.assertEqual(shown["current_profitability"], _result_values(result, calculation.tax_rate)[9])
        self.assertEqual(shown["planned_profitability"], f"{metrics.profitability * 100:,.2f}%".replace(",", " "))
        self.assertIsNone(tab.current_average_by_article[no_sales.article])
        # Ввод НПЦ меняет ожидаемую среднюю цену продажи и ПД, но не ТД/текущую оценку.
        save_override(self.app.db, result.article, 1000)
        tab.refresh(stamp=False)
        lower_plan = planned_overview_metrics(result, calculation.tax_rate, 1000)
        self.assertAlmostEqual(lower_plan.average_price, 1000 * metrics.average_price / current_ceiling)
        self.assertEqual(tab.profitability_by_article[result.article][1],
                         f"{lower_plan.profitability * 100:,.2f}%".replace(",", " "))
        self.assertAlmostEqual(tab.current_average_by_article[result.article], metrics.average_price)
        save_override(self.app.db, result.article, 1200)
        tab.refresh(stamp=False)
        higher_plan = planned_overview_metrics(result, calculation.tax_rate, 1200)
        self.assertEqual(tab.profitability_by_article[result.article][1],
                         f"{higher_plan.profitability * 100:,.2f}%".replace(",", " "))
        self.assertGreater(higher_plan.average_price, lower_plan.average_price)
        self.assertGreater(higher_plan.profitability, lower_plan.profitability)
        self.assertAlmostEqual(tab.current_average_by_article[result.article], metrics.average_price)
        clear_overrides(self.app.db)
        tab.refresh(stamp=False)
        self.assertEqual(tab.profitability_by_article[result.article][1],
                         f"{metrics.profitability * 100:,.2f}%".replace(",", " "))
        # Другой период лестницы пересчитывает и базовую оценку, и план по той же скидке.
        save_override(self.app.db, result.article, 1200)
        tab.refresh(stamp=False)
        self.app.overview_run_ids = {self.july_id}
        self.app._refresh_active_report_views()
        july = self.app._active_report_calculation()
        july_result = next(p for p in july.products if p.article == result.article)
        self.assertEqual(tab.profitability_by_article[result.article][0],
                         _result_values(july_result, july.tax_rate)[9])
        july_metrics = current_overview_metrics(july_result, july.tax_rate, current_ceiling)
        july_plan = planned_overview_metrics(july_result, july.tax_rate, 1200)
        self.assertAlmostEqual(tab.current_average_by_article[result.article], july_metrics.average_price)
        self.assertEqual(tab.profitability_by_article[result.article][1],
                         f"{july_plan.profitability * 100:,.2f}%".replace(",", " "))

    def test_price_ladder_profitability_can_use_its_own_multi_report_period(self):
        from types import SimpleNamespace
        from ozon_app.aggregation import aggregate_calculations
        from datetime import datetime
        from ozon_app.price_ladder import save_override
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot
        from ozon_app.overview_current import current_overview_metrics, planned_overview_metrics
        from ozon_app.ui import _profitability_text

        tab = self.app.price_ladder_tab
        self.assertIsNone(tab.period_run_ids)
        self.assertIn("как в Обзоре", tab.period_button_var.get())
        db = self.app.db
        both = aggregate_calculations([db.load_calculation(self.july_id), db.load_calculation(self.august_id)])
        result = next(p for p in both.products if p.units > 0 and p.cost_sold > 0 and p.ceiling_price)
        current_ceiling = result.ceiling_price * 1.1
        save_snapshots(db, '101', (
            PriceSnapshot('seller', datetime.now().astimezone().isoformat(), {result.article: round(current_ceiling * 100)}),
        ))
        save_override(db, result.article, 1000)
        # Активным остаётся только июль. Лестнице задаём июль+август другим
        # способом (как после мультивыбора в диалоге).
        self.app.overview_run_ids = {self.july_id}
        self.app.overview_selection_explicit = True
        self.app._refresh_active_report_views()
        tab.period_run_ids = {self.july_id, self.august_id}
        tab.refresh(stamp=False)
        self.assertEqual(self.app._active_report_calculation().period_end, date(2026, 7, 30))
        self.assertIn("2 отчета", tab.period_button_var.get())
        self.assertIn("03.07.2026–31.08.2026", tab.period_button_var.get())
        self.assertEqual(
            tab.profitability_by_article[result.article][0],
            _profitability_text(result.profitability(both.tax_rate), units=result.units, cost_sold=result.cost_sold),
        )
        self.assertEqual(
            tab.profitability_by_article[result.article][1],
            f"{planned_overview_metrics(result, both.tax_rate, 1000).profitability * 100:,.2f}%".replace(",", " "),
        )
        metrics = current_overview_metrics(result, both.tax_rate, current_ceiling)
        self.assertAlmostEqual(tab.current_average_by_article[result.article], metrics.average_price)
        # Глобальное переключение Обзора не сбрасывает собственный выбор лестницы.
        self.app.overview_run_ids = {self.august_id}
        self.app._refresh_active_report_views()
        self.assertEqual(tab.period_run_ids, {self.july_id, self.august_id})
        self.assertEqual(tab.profitability_by_article[result.article][0],
                         _profitability_text(result.profitability(both.tax_rate), units=result.units, cost_sold=result.cost_sold))
        self.assertAlmostEqual(tab.current_average_by_article[result.article], metrics.average_price)
        # Кнопка открывает диалог мультивыбора с текстами для лестницы.
        dialog = SimpleNamespace(confirmed=True, selected_run_ids={self.august_id})
        self.app.wait_window = lambda _dialog: None
        with patch("ozon_app.ui.OverviewReportSelectionDialog", return_value=dialog) as chooser:
            tab.choose_periods()
        self.assertEqual(chooser.call_args.kwargs["confirm_label"], "Применить периоды")
        self.assertIn("лестницы", chooser.call_args.kwargs["window_title"])
        self.assertEqual(tab.period_run_ids, {self.august_id})
        self.assertIn("1 отчёт", tab.period_button_var.get())
        # Возврат к синхронизации с Обзором.
        self.app.overview_run_ids = {self.july_id}
        self.app._refresh_active_report_views()
        tab.follow_overview_period()
        self.assertIsNone(tab.period_run_ids)
        self.assertIn("как в Обзоре", tab.period_button_var.get())
        self.assertFalse(self.callback_errors)

    def test_wb_competitor_links_appear_in_existing_competitor_tab(self):
        from ozon_app import browser_prices as bp
        from ozon_app import wb_prices as wb

        tab = self.app.competitor_prices_tab
        self.assertEqual(self.app.cost_catalog_tabs.tab(tab, "text"), "Цены конкурентов")
        self.assertNotIn("Конкуренты WB", [self.app.cost_catalog_tabs.tab(item, "text")
                                          for item in self.app.cost_catalog_tabs.tabs()])
        tab.platform.set("WB")
        tab.refresh(force=True)
        wb.save_card(self.app.db, "A", "https://www.wildberries.ru/catalog/987654321/detail.aspx", "Аналог WB", 3)
        tab.refresh(force=True)
        iid = "wb:A:987654321"
        self.assertTrue(tab.tree.exists(iid))
        self.assertEqual(tab.tree.item(iid, "text"), "Аналог WB")
        self.assertEqual(tab.tree.set(iid, "role"), "WB")
        self.assertEqual(tab.tree.set(iid, "ozon"), "987654321")
        self.assertEqual(tab.tree.set(iid, "card"), "—")
        from datetime import datetime
        wb.record_price(self.app.db, "987654321", 45000, checked_at=datetime.now().astimezone().isoformat())
        tab.refresh(force=True)
        self.assertEqual((tab.tree.set(iid, "card"), tab.tree.set(iid, "unit_card")),
                         ("450,00 ₽", "150,00 ₽"))
        wb.save_card(self.app.db, "A", "https://www.wildberries.ru/catalog/222222222/detail.aspx", "Старый аналог", 1)
        wb.record_price(self.app.db, "222222222", 43000, checked_at="2026-12-03T12:00:00+07:00")
        tab.refresh(force=True)
        stale = "wb:A:222222222"
        self.assertEqual(tab.tree.set(stale, "card"), "—")
        self.assertIn("устарела", tab.tree.set(stale, "checked"))
        self.assertEqual(bp.cards(self.app.db), [])
        tab.search.set("987654321")
        self.assertEqual(len(tab.tree.get_children()), 1)
        self.assertTrue(tab.tree.exists(iid))
        tab.search.set("нет такого")
        self.assertTrue(tab.tree.exists("empty:filter"))
        self.assertFalse(self.callback_errors)

    @patch("ozon_app.wb_prices_ui.request_graceful_close")
    @patch("ozon_app.wb_prices_ui.launch_automation_chrome")
    def test_wb_chrome_check_saves_both_prices_and_reports_failed_refresh(self, launch, close):
        import time
        from datetime import datetime
        from ozon_app import wb_prices as wb
        from ozon_app.wb_chrome import WbChromeQuote, WbChromeError

        tab = self.app.wb_prices_tab
        # A mocked card reader must never open or close the live scheduler's Chrome.
        launch.return_value.pid = 4321
        launch.return_value.poll.return_value = None
        nm_id = "26717167"
        url = f"https://www.wildberries.ru/catalog/{nm_id}/detail.aspx"
        wb.save_card(self.app.db, "A", url, "Горшок 3 л", 1)
        main = self.app.competitor_prices_tab
        main.platform.set("WB")
        main.refresh(force=True)
        main.tree.selection_set(f"wb:A:{nm_id}")
        checked = datetime.now().astimezone().isoformat(timespec="seconds")
        quote = WbChromeQuote(nm_id, "Горшок 3 л", "Москва", 34200, 35300, checked)

        def wait_for_check():
            deadline = time.monotonic() + 5
            while tab._check_job is not None and time.monotonic() < deadline:
                self.app.update()
                time.sleep(0.02)
            self.assertIsNone(tab._check_job)

        with patch("ozon_app.wb_prices_ui.collect_card", return_value=quote) as read, \
                patch("ozon_app.wb_prices_ui.messagebox.showinfo"):
            tab.check_selected()
            wait_for_check()
        read.assert_called_once()
        args, kwargs = read.call_args
        self.assertEqual(args, (nm_id, url))
        # Строка43: сборщик получает PID своего Chrome и общий флаг отмены.
        self.assertEqual(kwargs["process_id"], 4321)
        self.assertTrue(callable(kwargs["cancelled"]))
        latest = wb.latest_prices(self.app.db)[nm_id]
        self.assertEqual((latest["price_kopecks"], latest["regular_kopecks"]), (34200, 35300))
        self.assertEqual((latest["region"], latest["source"]), ("Москва", "Chrome WB"))
        self.assertEqual(latest["comment"], "Карточка WB: Горшок 3 л")
        self.assertIn("сохранено 1 из 1", tab.check_status.get())

        with patch("ozon_app.wb_prices_ui.collect_card", side_effect=WbChromeError("Нет цены")), \
                patch("ozon_app.wb_prices_ui.messagebox.showwarning") as warn:
            tab.check_selected()
            wait_for_check()
        self.assertEqual(len(wb.history(self.app.db, nm_id)), 1)
        self.assertIn("сохранено 0 из 1", tab.check_status.get())
        self.assertIn("Нет цены", tab.check_status.get())
        warn.assert_called_once()

        with patch("pythoncom.CoInitialize", side_effect=OSError("Нет доступа")), \
                patch("ozon_app.wb_prices_ui.messagebox.showwarning"):
            tab.check_selected()
            wait_for_check()
        self.assertIn("сохранено 0 из 1", tab.check_status.get())
        self.assertIn("Не проверено: 1", tab.check_status.get())
        self.assertEqual(launch.call_count, 2)
        self.assertEqual([call.args for call in close.call_args_list], [(4321,), (4321,)])
        self.assertFalse(self.callback_errors)

    @patch("ozon_app.wb_prices_ui.request_graceful_close")
    @patch("ozon_app.wb_prices_ui.launch_automation_chrome")
    def test_wb_batch_reads_shared_card_once_and_reports_partial_result(self, launch, close):
        import time
        from datetime import datetime
        from ozon_app import wb_prices as wb
        from ozon_app.wb_chrome import WbChromeQuote, WbChromeError

        tab = self.app.wb_prices_tab
        launch.return_value.pid = 4321
        launch.return_value.poll.return_value = None
        first = "26717167"
        second = "26717189"
        for article, nm_id in (("A", first), ("C", first), ("A", second)):
            wb.save_card(self.app.db, article,
                         f"https://www.wildberries.ru/catalog/{nm_id}/detail.aspx", "Горшок", 1)
        checked = datetime.now().astimezone().isoformat(timespec="seconds")

        def read(nm_id, url, **kwargs):
            if nm_id == second:
                raise WbChromeError("Карточка не загрузилась")
            return WbChromeQuote(nm_id, "Горшок", "Москва", 34200, 35300, checked)

        with patch("ozon_app.wb_prices_ui.collect_card", side_effect=read) as reader, \
                patch("ozon_app.wb_prices_ui.messagebox.showwarning") as warning:
            tab.check_all()
            deadline = time.monotonic() + 5
            while tab._check_job is not None and time.monotonic() < deadline:
                self.app.update()
                time.sleep(0.02)
        self.assertIsNone(tab._check_job)
        self.assertEqual(reader.call_count, 2)
        launch.assert_called_once_with("about:blank")
        close.assert_called_once_with(4321)
        self.assertEqual(set(wb.latest_prices(self.app.db)), {first})
        self.assertIn("сохранено 1 из 2", tab.check_status.get())
        self.assertIn(second, tab.check_status.get())
        warning.assert_called_once()
        self.assertFalse(self.callback_errors)

    def test_price_ladder_shows_stale_site_price_as_unavailable(self):
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot

        article = PRODUCTS[0].article
        save_snapshots(self.app.db, '101', (
            PriceSnapshot('seller', '2026-12-19T08:00:00+00:00', {article: 27700}),
            PriceSnapshot('site', '2026-12-19T08:05:00+00:00', {article: 25300}),
        ))
        save_snapshots(self.app.db, '101', (
            PriceSnapshot('seller', '2026-12-19T10:30:00+00:00', {article: 24300}),
        ))
        tab = self.app.price_ladder_tab
        tab.refresh()
        row = next(row for row in tab.all_rows if row.article == article)
        self.assertTrue(row.site_price_stale)
        self.assertIsNone(row.site_price)
        self.assertIn('ЦС устарела', tab.updated_var.cget('text'))
        self.assertIn('19.12.2026', tab.updated_var.cget('text'))

    def test_price_ladder_shows_site_source_in_its_own_column_not_in_ladder_check(self):
        from ozon_app.browser_prices import save_card
        from ozon_app.price_ladder_ui import LADDER_COLUMN_SPECS
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot
        article = PRODUCTS[0].article
        save_snapshots(self.app.db, "101", (
            PriceSnapshot("seller", "2026-12-19T08:00:00+07:00", {article: 11150}),
        ))
        save_card(self.app.db, article, "https://www.ozon.ru/product/test-111111111/", "own", "Наша карточка", 1)
        with self.app.db.transaction() as con:
            con.execute("INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)", ("z" * 32, "2026-12-19", "2026-12-19", 1., 1, 1, "ok"))
            con.execute("INSERT INTO browser_price_observations VALUES(?,?,?,?,?,?)", ("z" * 32, "111111111", "2026-12-19T14:45:00+00:00", 11000, 11150, "Наша карточка"))
        tab = self.app.price_ladder_tab
        tab.refresh()
        index = next(i for i, row in enumerate(tab.all_rows) if row.article == article)
        values = tab.tree.item(str(index), "values")
        shown = dict(zip((column for column, _title, _width in LADDER_COLUMN_SPECS), values))
        from datetime import datetime
        local_checked = datetime.fromisoformat("2026-12-19T14:45:00+00:00").astimezone()
        self.assertEqual(shown["site_source_note"], f"Chrome {local_checked:%d.%m %H:%M}")
        self.assertNotIn("Chrome", shown["status"])
        self.assertEqual(shown["status"], "в лестнице")

    def test_price_ladder_can_queue_our_chrome_card_after_incomplete_api_report(self):
        from ozon_app.browser_prices import save_card
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot

        article = PRODUCTS[0].article
        product_id = '303030303'
        save_card(self.app.db, article, f'https://www.ozon.ru/product/test-{product_id}/',
                  'own', 'Наш товар', 1)
        save_snapshots(self.app.db, '101', (
            PriceSnapshot('seller', '2026-12-19T10:30:00+00:00', {article: 24300}),
        ))
        tab = self.app.price_ladder_tab
        tab.refresh()
        with patch.object(self.app.browser_prices_tab, 'request', return_value='test-job') as request, \
                patch.object(tab, 'after'):
            tab._queue_browser_confirmation(check_all=True)
        request.assert_called_once_with(product_ids={product_id}, follow_wb=False)


    def test_price_ladder_has_refresh_button_and_last_update_time(self):
        from ozon_app.price_ladder import LAST_REFRESH_SETTING, last_refreshed
        tab = self.app.price_ladder_tab
        self.app.notebook.select(self.app.cost_catalog_tab)
        self.app.cost_catalog_tabs.select(tab)
        self.settle()
        self.assertIn("Обновить предельные цены", tab.refresh_button.cget("text"))
        self.assertIn("Изменить цену выбранного", tab.edit_button.cget("text"))
        self.assertIn("Сбросить все новые цены", tab.reset_all_button.cget("text"))
        self.assertIn("competitor_name", tab.tree["columns"])
        self.assertIn("competitor_url", tab.tree["columns"])
        self.assertIn("wb_min", tab.tree["columns"]); self.assertIn("wb_name", tab.tree["columns"]); self.assertIn("wb_url", tab.tree["columns"])
        # Старые сохранённые настройки без новых столбцов дополняются ими рядом с ценой Ozon.
        old = '{"version":1,"columns":[{"id":"category","visible":true},{"id":"volume","visible":true},{"id":"article","visible":true},{"id":"ceiling","visible":true},{"id":"competitor_min","visible":true},{"id":"edited","visible":true}]}'
        tab._migrate_new_columns(old)
        ids = [p.column_id for p in tab.column_preferences]
        self.assertEqual(ids[ids.index("volume")+1], "pack_qty")
        self.assertEqual(ids[ids.index("ceiling")+1], "site_price")
        self.assertEqual(ids[ids.index("site_price")+1], "site_source_note")
        self.assertEqual(ids[ids.index("competitor_min")+1:ids.index("competitor_min")+6],
                         ["competitor_name","competitor_url","wb_min","wb_name","wb_url"])
        self.assertEqual(ids[ids.index("edited")+1:ids.index("edited")+7],
                         ["expected_site_price", "dumping_price", "dumping_note", "current_average_price", "current_profitability", "planned_profitability"])
        from ozon_app.heading_tooltips import heading_tooltip_text
        from ozon_app.price_ladder_ui import LADDER_COLUMN_SPECS
        self.assertEqual(tab.tree.heading("volume", "text"), "V")
        self.assertEqual(tab.tree.heading("pack_qty", "text"), "уп.шт.")
        self.assertEqual(tab.tree.heading("category", "text"), "Кат.")
        self.assertEqual(tab.tree.heading("article", "text"), "Арт.")
        self.assertEqual(tab.tree.heading("ceiling", "text"), "ПЦ")
        self.assertEqual(tab.tree.heading("site_price", "text"), "ЦС")
        self.assertEqual(tab.tree.heading("site_source_note", "text"), "Источник ЦС")
        self.assertEqual(tab.tree.heading("edited", "text"), "НПЦ")
        self.assertEqual(tab.tree.heading("current_profitability", "text"), "ТД")
        self.assertEqual(tab.tree.heading("planned_profitability", "text"), "ПД")
        self.assertEqual(tab.tree.heading("current_average_price", "text"), "Текущая средняя цена")
        self.assertEqual(tab.tree.heading("expected_site_price", "text"), "ОЦС")
        self.assertEqual(tab.tree.heading("dumping_price", "text"), "ДМП")
        self.assertEqual(tab.tree.heading("dumping_note", "text"), "Пояснение ДМП")
        self.assertEqual(tab.tree.heading("status", "text"), "Проверка лестницы")
        self.assertEqual(tab.tree.heading("competitor_name", "text"), "KZN")
        self.assertEqual(tab.tree.heading("competitor_url", "text"), "CZN")
        self.assertEqual(tab.tree.heading("wb_name", "text"), "KWB")
        self.assertEqual(tab.tree.heading("wb_url", "text"), "CWB")
        self.assertIn("наша актуальная предельная цена продавца на Ozon", heading_tooltip_text(tab.tree,"ceiling"))
        self.assertIn("Цена сайта — наша публичная цена", heading_tooltip_text(tab.tree,"site_price"))
        self.assertIn("упаковке", heading_tooltip_text(tab.tree,"pack_qty"))
        self.assertIn("конкурента Ozon", heading_tooltip_text(tab.tree,"pack_qty"))
        self.assertIn("нашу карточку Ozon", heading_tooltip_text(tab.tree,"article"))
        for column_id, _heading, _width in LADDER_COLUMN_SPECS:
            self.assertTrue(heading_tooltip_text(tab.tree, column_id).strip())
        self.assertIn("текущая фактическая доходность", heading_tooltip_text(tab.tree, "current_profitability"))
        self.assertIn("текущая средняя доходность", heading_tooltip_text(tab.tree, "planned_profitability"))
        self.assertIn("Текущая средняя цена", heading_tooltip_text(tab.tree, "current_average_price"))
        self.assertIn("Ожидаемая средняя цена продажи = НПЦ", heading_tooltip_text(tab.tree, "planned_profitability"))
        self.assertIn("При вводе или сбросе НПЦ ПД пересчитывается сразу", heading_tooltip_text(tab.tree, "planned_profitability"))
        self.assertIn("прогноз", heading_tooltip_text(tab.tree, "expected_site_price").casefold())
        self.assertIn("ниже", heading_tooltip_text(tab.tree, "dumping_price").casefold())
        # Реальный ReportTotals-app должен иметь менеджер подсказок, а наведение
        # на заголовок «Пр. цена» — выбрать именно его поясняющий текст.
        manager = self.app._heading_tooltips
        tab.tree.update_idletasks()
        x_ceiling = next(x for x in range(tab.tree.winfo_width())
                         if tab.tree.identify_region(x, 10) == "heading" and tab._column_key(x) == "ceiling")
        manager._on_motion(type("Motion", (), {"widget": tab.tree, "x": x_ceiling, "y": 10,
                                               "x_root": tab.tree.winfo_rootx() + x_ceiling,
                                               "y_root": tab.tree.winfo_rooty() + 10})())
        self.assertIsNotNone(manager._tooltip)
        self.assertTrue(manager._tooltip.text().startswith("Пр. цена — наша актуальная предельная цена"))
        self.assertIsNotNone(manager._tooltip.tipwindow)
        manager._hide_tooltip()
        # Проверяем не только прямой вызов, но и что классовая привязка <Motion>
        # реально доставляет движение к заголовку нашему менеджеру.
        tab.tree.event_generate("<Motion>", x=x_ceiling, y=10, when="now")
        self.app.update()
        self.assertEqual(manager._current_heading, (str(tab.tree), "ceiling"))
        self.assertIsNotNone(manager._tooltip.tipwindow)
        self.assertTrue(manager._tooltip.tipwindow.winfo_viewable())
        self.assertEqual(manager._tooltip.tipwindow.attributes("-topmost"), 1)
        manager._hide_tooltip()
        self.app.db.set_setting(LAST_REFRESH_SETTING, "1000")
        tab.refresh(stamp=False)
        self.assertIn("Последняя проверка Ozon", tab.updated_var.cget("text"))
        self.assertIn("нет данных", tab.updated_var.cget("text"))
        with patch.object(self.app.price_monitor, "credentials", object()), patch.object(
            self.app.price_monitor, "refresh", return_value=False
        ) as fetch_prices:
            tab.refresh_button.invoke()
        fetch_prices.assert_called_once_with()
        tab.refresh(stamp=True)
        self.settle()
        self.assertEqual(last_refreshed(self.app.db), 1000)
        self.assertIn("Последняя проверка Ozon", tab.updated_var.cget("text"))
        # Новая цена действительно редактируется прямо в таблице и сохраняется.
        from ozon_app.price_ladder import load_overrides
        if tab.rows:
            from dataclasses import replace
            with patch("ozon_app.chrome_links.open_in_chrome") as opened:
                tab.rows[0] = replace(tab.rows[0], competitor_name="Победитель", competitor_url="https://www.ozon.ru/product/test-121212121/", own_url="https://www.ozon.ru/product/test-303030303/")
                tab.open_competitor_link(0)
                opened.assert_called_once_with("https://www.ozon.ru/product/test-121212121/")
                tab.open_competitor_link(0, "wb")
                opened.assert_called_once()
                opened.reset_mock()
                tab.open_our_link(0)
                opened.assert_called_once_with("https://www.ozon.ru/product/test-303030303/")
                opened.reset_mock()
                tab.tree.see("0"); self.settle()
                bbox = tab.tree.bbox("0", "#1")
                self.assertIsNotNone(bbox)
                x_article = next(x for x in range(tab.tree.winfo_width()) if tab._column_key(x) == "article")
                self.assertTrue(tab.tree.identify_row(bbox[1] + 2))
                tab.tree.event_generate("<ButtonRelease-1>", x=x_article + 1, y=bbox[1] + 2)
                opened.assert_not_called()
                tab._double_click(type("Click", (), {"x": x_article + 1, "y": bbox[1] + 2})())
                opened.assert_called_once_with("https://www.ozon.ru/product/test-303030303/")
                tab.all_rows[0] = replace(tab.all_rows[0], competitor_lower=True)
                tab._render_rows()
                self.assertIn("competitor_lower", tab.tree.item("0", "tags"))
                self.assertEqual(str(tab.tree.tag_configure("competitor_lower", "background")), "#806a00")
            tab.refresh()
            article = tab.rows[0].article
            tab.tree.selection_set("0")
            tab.edit_selected()
            self.settle()
            self.assertIsNotNone(tab.editor)
            self.assertGreaterEqual(tab.editor.winfo_width(), 210)
            self.assertGreaterEqual(tab.editor.winfo_height(), 34)
            tab.editor.delete(0, "end")
            tab.editor.insert(0, "123,45")
            tab._commit_editor()
            self.settle()
            self.assertIsNone(tab.editor)
            self.assertEqual(load_overrides(self.app.db)[article], 123.45)
            # Столбцы настраиваются как в других таблицах: скрытие столбца применяется.
            from ozon_app.price_ladder_ui import LADDER_COLUMN_SPECS
            from ozon_app.overview_column_settings import normalize_column_preferences
            prefs = normalize_column_preferences([{"id": c, "visible": c != "status"} for c, _t, _w in LADDER_COLUMN_SPECS], LADDER_COLUMN_SPECS)
            tab.column_preferences = prefs
            tab._apply_column_preferences()
            self.assertNotIn("status", tuple(str(v) for v in tab.tree.cget("displaycolumns")))
            tab.column_preferences = normalize_column_preferences("", LADDER_COLUMN_SPECS)
            tab._apply_column_preferences()
            # Фильтр по категории/поиску и сортировка по артикулу и цене.
            tab.category_var.set(tab.all_rows[0].category); tab._render_rows()
            self.assertTrue(tab.rows and all(r.category == tab.all_rows[0].category for r in tab.rows))
            tab.category_var.set("Все категории"); tab.search_var.set(tab.all_rows[0].article); self.settle()
            self.assertTrue(tab.rows and all(tab.all_rows[0].article.casefold() in r.article.casefold() for r in tab.rows))
            tab.search_var.set(""); self.settle()
            tab.sort_column = None; tab.sort_by("article")
            self.assertEqual([r.article.casefold() for r in tab.rows], sorted(r.article.casefold() for r in tab.rows))
            tab.sort_by("article")
            self.assertEqual([r.article.casefold() for r in tab.rows], sorted((r.article.casefold() for r in tab.rows), reverse=True))
            tab.sort_column = None; tab.sort_by("ceiling")
            prices = [r.ceiling for r in tab.rows if r.ceiling is not None]
            self.assertEqual(prices, sorted(prices))

    def test_orders_on_main_chart_without_financial_reports(self):
        from datetime import date, timedelta
        from ozon_app.order_demand import ORDER_LABEL
        from ozon_app.order_sync import import_orders
        from ozon_app.seller_prices import SellerCredentials
        from tests.test_order_cohorts import contents, row

        d = (date.today() - timedelta(days=3)).isoformat()
        file = Path(self.app.service.paths["exports"]) / "orders.csv"
        file.write_bytes(contents(row("new", d, "Доставляется", qty=6)))
        import_orders(self.app.db, "101", None, [file])
        self.app.price_monitor.credentials = SellerCredentials("101", "TEST")
        tab = self.app.price_analysis_tab
        self.app.geometry("1180x720+0+0")
        self.app.notebook.select(tab)
        tab.set_runs([])
        tab.articles = {"POT"}
        tab.metric_combo.set(ORDER_LABEL)
        tab.metric_combo.event_generate("<<ComboboxSelected>>")
        self.settle()
        tree = tab.order_tree
        r, = tree.get_children()
        self.assertEqual((tree.set(r, "ordered"), tree.set(r, "orders"), tree.set(r, "open")), ("6", "1", "6"))
        self.assertTrue(tab.scatter_button.instate(["disabled"]))
        self.assertEqual([p.ordered for _, _, p in tab.markers], [6])
        self.assertFalse(tab.export_button.instate(["disabled"]))
        self.assertEqual(self.callback_errors, [])

    def test_price_analysis_uses_saved_periods_and_draws_both_views(self) -> None:
        from ozon_app.price_analysis_ui import PRICE_LABEL

        tab = self.app.price_analysis_tab
        tab.price_var.set(PRICE_LABEL)
        self.app.geometry("1180x720+0+0")
        self.app.notebook.select(tab)
        self.settle()
        self.assertEqual(self.app.notebook.tab(tab, "text"), "◎ Анализ")

        tab.articles = {"A", "B"}
        tab.refresh()
        self.settle()
        self.assertEqual(tab.tree.get_children(), (str(self.july_id), str(self.august_id)))
        self.assertEqual(len(tab.markers), 4)

        tab.metric_combo.set("Доходность, %")
        tab.metric_combo.event_generate("<<ComboboxSelected>>")
        tab.view_var.set("scatter")
        tab.draw()
        self.assertEqual(len(tab.markers), 2)
        x, y, point = tab.markers[0]
        tab.canvas.event_generate("<Motion>", x=round(x), y=round(y))
        self.settle()
        self.assertTrue(tab.canvas.find_withtag("tooltip"))
        self.assertEqual(point.run_id, self.july_id)

        tab.period_mode, tab.years = "custom", {2025}
        tab.refresh()
        self.assertEqual(tab.tree.get_children(), ())
        self.assertEqual(tab.markers, [])

    def test_seller_price_refresh_updates_an_open_chart_without_a_new_financial_report(self) -> None:
        from datetime import datetime, timezone
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot, SellerCredentials
        from ozon_app.price_analysis_ui import SITE_PRICE_LABEL

        app = self.app
        app.geometry("1180x720+0+0")
        tab = app.price_analysis_tab
        app.notebook.select(tab)
        app.price_monitor.credentials = SellerCredentials("101", "TEST")
        tab.articles = {"A"}
        tab.refresh()
        self.settle()
        row_id = str(self.august_id)
        previous = tab.tree.set(row_id, "net_profit")
        at = datetime(2026, 8, 28, 14, 30).astimezone().astimezone(timezone.utc).isoformat()
        save_snapshots(app.db, "101", (PriceSnapshot("seller", at, {"A": 177000}),
                                      PriceSnapshot("site", at, {"A": 175000})))
        app.price_monitor._render()
        self.settle()
        self.assertEqual(tab.tree.set(row_id, "ceiling_price"), "1 770.00 ₽")
        self.assertEqual(tab.tree.set(row_id, "site"), "1 750.00 ₽")
        self.assertEqual(tab.tree.set(row_id, "checked"), "28.08.2026 14:30:00")
        self.assertEqual(tab.tree.set(row_id, "net_profit"), previous)
        self.assertTrue(any(p.run_id is None and p.at.day == 28 for _, _, p in tab.markers))
        tab.view_var.set("scatter")
        tab.draw()
        self.assertFalse(any(p.run_id == self.august_id for _, _, p in tab.markers))
        tab.price_var.set(SITE_PRICE_LABEL)
        tab.draw()
        self.assertEqual(tab.view_var.get(), "time")
        self.assertTrue(any(p.run_id is None and p.site_price == 1750 for _, _, p in tab.markers))
        self.assertEqual(app.db.load_calculation(self.august_id).products[0].ceiling_price, (1600 + 1650) / 2)

    def test_ceiling_price_history_updates_overview_and_price_chart(self) -> None:
        from ozon_app.price_analysis_ui import CEILING_PRICE_LABEL

        self.app.geometry("1180x720+0+0")
        self.app.open_ceiling_price_history("A", self.july_id)
        self.settle()
        history = self.app.ceiling_price_history_tab
        self.assertEqual(self.app.cost_catalog_tabs.select(), str(history))
        self.assertEqual(history.tree.set(f"{self.august_id}/A", "source"), "Из начислений")
        # July's legacy file has only a two-item sale, without any discount history.
        self.assertEqual(history.tree.set(f"{self.july_id}/A", "source"), "Оценка")
        with patch("ozon_app.ceiling_price_history_ui.simpledialog.askstring", return_value="1 580,50"):
            history.edit_button.invoke()
        self.settle()
        self.assertEqual(history.tree.set(f"{self.july_id}/A", "source"), "Вручную")

        self.app.open_ceiling_price_history("A", self.august_id)
        self.settle()
        with patch("ozon_app.ceiling_price_history_ui.simpledialog.askstring", return_value="1680") as ask:
            history.edit_button.invoke()
            self.assertEqual(ask.call_args.kwargs["initialvalue"], "1625")
        self.settle()
        self.assertEqual(history.tree.set(f"{self.august_id}/A", "source"), "Вручную")
        self.app.select_run(self.august_id)
        self.assertEqual(self.app.overview_tree.set("A", "ceiling_price"), "1 680.00 ₽")
        self.app.select_run(self.july_id)
        self.assertEqual(self.app.overview_tree.set("A", "ceiling_price"), "1 580.50 ₽")
        tab = self.app.price_analysis_tab
        self.app.notebook.select(tab)
        tab.articles = {"A"}
        self.assertEqual(tab.price_var.get(), CEILING_PRICE_LABEL)
        tab.refresh()
        self.settle()
        self.assertEqual([p.ceiling_price for p in tab.points], [1580.50, 1680])
        self.assertEqual(tab.tree.set(str(self.august_id), "ceiling_price"), "1 680.00 ₽")
        for view in ("time", "scatter"):
            with self.subTest(view=view):
                tab.view_var.set(view)
                tab.draw()
                self.assertEqual(
                    {tab.canvas.itemcget(item, "text") for item in tab.canvas.find_withtag("ceiling_price_label")},
                    {"1 580.50 ₽", "1 680.00 ₽"},
                )

    def test_period_basis_is_reloaded_when_sync_finishes_without_a_new_report(self):
        app = self.app
        app.select_run(self.august_id)
        self.assertEqual(app.overview_tree.set("A", "ceiling_price"), "1 625.00 ₽")
        app.db.save_manual_ceiling_price(self.august_id, "A", 1700)
        app._refresh_ozon_controls()
        self.settle()
        self.assertEqual(app.overview_tree.set("A", "ceiling_price"), "1 700.00 ₽")
        row = next(p for p in app.price_ladder_tab._ladder_calculation().products if p.article == "A")
        self.assertEqual(row.ceiling_price, 1700)

    def test_catalog_extends_manual_and_report_prices_in_the_same_grid(self) -> None:
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import SELLER_PRICE, SITE_PRICE, PriceSnapshot

        database = self.app.db
        database.save_manual_ceiling_price(self.july_id, "A", 1580.50)
        save_snapshots(database, "42", (
            PriceSnapshot(SELLER_PRICE, "2026-12-04T04:00:00+00:00", {"A": 21100}),
            PriceSnapshot(SITE_PRICE, "2026-12-05T04:00:00+00:00", {"A": 19000}),
        ))
        save_snapshots(database, "42", (
            PriceSnapshot(SELLER_PRICE, "2026-12-05T04:10:00+00:00", {"A": 22000}),
        ))
        self.app.open_ceiling_price_history("A", self.august_id)
        self.settle()
        tab = self.app.ceiling_price_history_tab
        self.assertEqual(self.app.cost_catalog_tabs.tab(tab, "text"), "Предельные цены")

        tree = tab.tree
        self.assertTrue(tab.period_only.get())
        self.assertEqual(tree.get_children(), (f"{self.august_id}/A", f"{self.july_id}/A"))
        self.assertIn("1600 ₽ × 1 + 1650 ₽ × 1", tab.detail.get())
        tab.period_only.set(False)
        tab.refresh()
        latest, previous, august, july = tree.get_children()
        self.assertEqual((august, july), (f"{self.august_id}/A", f"{self.july_id}/A"))
        self.assertEqual(tree.set(latest, "source"), "Ozon API")
        self.assertEqual(tree.set(latest, "price"), "220.00 ₽")
        self.assertEqual(tree.set(latest, "site"), "190.00 ₽")
        self.assertEqual(tree.set(previous, "price"), "211.00 ₽")
        self.assertEqual(tree.set(previous, "site"), "—")
        self.assertEqual(tree.set(july, "source"), "Вручную")
        self.assertEqual(tree.set(july, "price"), "1 580.50 ₽")
        self.assertEqual(tree.set(august, "source"), "Из начислений")
        self.assertEqual(tree.set(august, "price"), "1 625.00 ₽")
        tree.selection_set(latest)
        self.settle()
        self.assertTrue(tab.edit_button.instate(["disabled"]))
        tab.journal_button.invoke()
        self.assertEqual(tab.search.get(), "A")
        self.assertEqual(tree.get_children(), (latest, previous, august, july))

    def test_settings_tab_scrolls_so_bottom_controls_are_reachable_on_short_screen(self):
        self.app.notebook.select(self.app.settings_host)
        self.app.geometry("1180x720+0+0")
        self.settle()
        canvas = self.app.settings_canvas
        content = self.app.settings_tab
        bottom_note = self.app.seller_sync_panel.time_note
        self.assertIs(canvas.master, self.app.settings_host)
        self.assertEqual(str(self.app.notebook.select()), str(self.app.settings_host))
        # Нижний блок не помещается сразу — именно это было на скриншоте пользователя.
        self.assertGreater(content.winfo_reqheight(), canvas.winfo_height())
        canvas.yview_moveto(0.0)
        self.settle()
        self.assertLess(canvas.yview()[1], 0.999)
        self.assertGreater(bottom_note.winfo_rooty(), canvas.winfo_rooty() + canvas.winfo_height())
        # Полоса прокрутки/программная прокрутка доводит до самого нижнего контроля.
        canvas.yview_moveto(1.0)
        self.settle()
        self.assertGreaterEqual(canvas.yview()[1], 0.999)
        bottom_edge = bottom_note.winfo_rooty() + bottom_note.winfo_height()
        self.assertLessEqual(bottom_edge, canvas.winfo_rooty() + canvas.winfo_height() + 2)
        # Колесо мыши над содержимым настроек прокручивает внешний холст.
        canvas.yview_moveto(0.0)
        self.settle()
        before = float(canvas.yview()[0])
        bottom_note.event_generate("<MouseWheel>", delta=-120)
        self.settle()
        self.assertGreater(float(canvas.yview()[0]), before)

    def test_short_tab_labels_fit_minimum_window_and_each_has_full_tooltip(self):
        from ozon_app.tab_labels import TAB_DESCRIPTIONS, TAB_TITLES

        self.app.geometry("1180x720+0+0")
        self.settle()
        notebook = self.app.notebook
        displayed = [notebook.tab(i, "text") for i in range(notebook.index("end"))]
        self.assertEqual(displayed, list(TAB_TITLES.values()))
        # Ни одна подпись включая значок не выходит за правую границу окна.
        boxes = [notebook.bbox(i) for i in range(notebook.index("end"))]
        self.assertTrue(all(box and box[0] + box[2] <= notebook.winfo_width() + 1 for box in boxes))
        # У каждой вкладки есть полное описание для подсказки при наведении.
        self.assertIsNotNone(self.app._tab_tooltip)
        for index, key in enumerate(TAB_TITLES):
            self.app._tab_tooltip_index = index
            self.assertEqual(self.app._tab_tooltip_text(), TAB_DESCRIPTIONS[key])
            self.assertTrue(TAB_TITLES[key].startswith(("◉", "▤", "≡", "▥", "₽", "↺", "↗", "◎", "⇄", "?", "◈", "⚙")))
        self.app._tab_tooltip_index = None
        self.assertEqual(self.app._tab_tooltip_text(), "")
        # Вложенные вкладки справочника цен при минимальной ширине тоже не обрезаны.
        self.app.notebook.select(self.app.cost_catalog_tab)
        self.settle()
        nested = self.app.cost_catalog_tabs
        for index in range(nested.index("end")):
            box = nested.bbox(index)
            self.assertTrue(box and box[0] + box[2] <= nested.winfo_width() + 1)

    def test_schedule_settings_roundtrip_without_contacting_ozon(self):
        from ozon_app.seller_prices import SellerCredentials
        from ozon_app.demand_schedule import Plan

        self.app.notebook.select(self.app.settings_host)
        panel = self.app.seller_sync_panel
        self.app.price_monitor.credentials = SellerCredentials("101", "TEST")
        with patch.object(panel.scheduler, "_registration"):
            panel.schedule_button.invoke()
            dialog = panel.scheduler.dialog
            self.assertEqual((dialog.interval.get(), dialog.unit.get()), ("3","ч"))
            self.assertTrue(dialog.startup.get() and dialog.catch_up.get())
            dialog.mode.set("clock")
            dialog.times.set("25:10")
            dialog.save()
            self.assertTrue(dialog.feedback.get())
            dialog.times.set("14:00, 8:00")
            dialog.catch_up.set(False)
            dialog.save()
            plan = Plan(**panel.scheduler.profile()["plan"])
            self.assertEqual((plan.mode, plan.times, plan.catch_up), ("clock",("08:00","14:00"),False))
            panel.schedule_button.invoke()
            dialog = panel.scheduler.dialog
            dialog.mode.set("interval")
            dialog.interval.set("45")
            dialog.unit.set("мин")
            dialog.save()
            self.assertEqual(Plan(**panel.scheduler.profile()["plan"]).minutes,45)
            panel.schedule_button.invoke()
            panel.scheduler.dialog.enabled.set(False)
            panel.scheduler.dialog.save()
        self.assertFalse(panel.scheduler.profile()["plan"]["enabled"])

    def test_ozon_connection_uses_clipboard_without_typing(self) -> None:
        self.app.notebook.select(self.app.settings_host)
        self.settle()
        panel = self.app.seller_sync_panel
        # Надпись рядом с обновлением цен должна сразу объяснять отсутствие периода цен и московские сутки заказов.
        inline_hint = str(panel.time_note.cget("text"))
        self.assertIn("только текущий срез", inline_hint)
        self.assertIn("московским суткам", inline_hint)
        self.assertIn("Расписание", inline_hint)
        self.assertEqual(self.app.notebook.tab(self.app.cost_catalog_tab, "text"), "◈ Цены")
        self.assertTrue(panel.update.winfo_ismapped())
        self.assertEqual(panel.update.cget("text"), "Обновить цены и заказы")
        self.assertEqual(panel.reports.cget("text"), "Обновить отчёты")
        with patch.object(panel, "start") as action:
            self.app._open_ozon_update()
            action.assert_not_called()
            panel.update.invoke()
            action.assert_called_once_with("demand")
            panel.reports.invoke()
            action.assert_called_with("finance")
        panel.connect.invoke()
        self.settle()
        monitor = self.app.price_monitor
        dialog = monitor.dialog

        def copy(value: str) -> None:
            self.app.clipboard_clear()
            self.app.clipboard_append(value)
            self.settle()

        # При выделении мышью рядом часто попадает точка/пробел — вставка должна их очистить.
        copy("  420001. ")
        dialog.paste_client_button.invoke()
        self.assertEqual(dialog.client_field.get(), "420001")
        # Поля можно редактировать вручную, если пользователь не хочет кнопку «Вставить».
        self.assertEqual(str(dialog.client_field.cget("state")), "normal")
        self.assertEqual(str(dialog.key_field.cget("state")), "normal")
        dialog.client_field.delete(0, "end")
        dialog.client_field.insert(0, "420002")
        self.assertEqual(dialog.client_id.get(), "420002")
        dialog.client_field.delete(0, "end")
        dialog.client_field.insert(0, "420001")

        copy("not-an-id")
        dialog.paste_client_button.invoke()
        self.assertEqual(dialog.client_id.get(), "420001")
        self.assertIn("цифр", dialog.feedback.get())

        copy("example-key-for-test.\r\n")
        dialog.key_field.event_generate("<<Paste>>")
        self.settle()
        self.assertEqual(dialog.key.get(), "example-key-for-test")
        self.assertEqual(str(dialog.key_field.cget("show")), "*")
        with patch("ozon_app.price_monitor_ui.save_credentials") as store, patch.object(monitor, "refresh") as refresh:
            dialog.connect_button.invoke()
        self.assertEqual(store.call_args.args[0].client_id, "420001")
        self.assertEqual(store.call_args.args[0].api_key, "example-key-for-test")
        refresh.assert_called_once()
        self.assertEqual(dialog.key.get(), "")
        self.app.clipboard_clear()

    def test_archive_filters_in_overview_and_price_history(self) -> None:
        self.app.select_run(self.july_id)
        tree = self.app.overview_tree
        self.assertTrue(tree.exists("B"))
        total = self.app.kpi_vars["revenue"].get()
        filtered_revenue = self.app.category_kpi_vars["revenue"].get()

        self.app.products_tree.selection_set("B")
        self.app.toggle_product()
        self.settle()
        self.assertFalse(tree.exists("B"))
        self.assertTrue(tree.exists("A"))
        self.assertNotEqual(self.app.category_kpi_vars["revenue"].get(), filtered_revenue)

        self.app.overview_show_archived_var.set(True)
        self.app._populate_overview()
        self.assertTrue(tree.exists("B"))
        self.assertEqual(self.app.category_kpi_vars["revenue"].get(), filtered_revenue)
        self.app._reset_overview_filters()
        self.assertFalse(tree.exists("B"))
        self.assertEqual(self.app.kpi_vars["revenue"].get(), total)

        self.app.open_ceiling_price_history("B", self.july_id)
        self.settle()
        history = self.app.ceiling_price_history_tab
        self.assertFalse(history.tree.exists(f"{self.july_id}/B"))
        history.show_archived.set(True)
        history.refresh()
        self.assertTrue(history.tree.exists(f"{self.july_id}/B"))
        history.show_archived.set(False)
        history.refresh()
        self.assertFalse(history.tree.exists(f"{self.july_id}/B"))

    def test_price_analysis_picker_excludes_archived_products(self) -> None:
        tab = self.app.price_analysis_tab
        tab.articles = {"A", "B"}
        archived = self.app.db.product_map()["B"]
        archived.active = False
        self.app.db.save_product(archived)
        self.app.notebook.select(tab)
        self.settle()
        self.assertEqual(tab.articles, {"A"})
        with patch("ozon_app.price_analysis_ui.ProductSelectionDialog") as picker, patch.object(tab, "wait_window"):
            picker.return_value.result = None
            tab.choose_products()
        products = picker.call_args.args[1]
        self.assertIn("A", products)
        self.assertNotIn("B", products)

    def test_price_analysis_product_picker_keeps_selection_across_searches(self) -> None:
        from ozon_app.price_analysis_ui import ProductSelectionDialog

        products = {"A": "Горшок", "B": "Набор", "C": "Кашпо"}
        dialog = ProductSelectionDialog(self.app, products, {"A"})
        dialog.query.set("набор")
        dialog.listbox.selection_set(0)
        dialog.listbox.event_generate("<<ListboxSelect>>")
        dialog._confirm()
        self.assertEqual(dialog.result, {"A", "B"})

        dialog = ProductSelectionDialog(self.app, products, set())
        dialog.query.set("набор")
        dialog._select_all()
        self.assertEqual(dialog.count.get(), "Выбрано: 3")
        dialog._confirm()
        self.assertEqual(dialog.result, {"A", "B", "C"})

        dialog = ProductSelectionDialog(self.app, products, set(products))
        dialog.query.set("набор")
        dialog._clear()
        dialog._confirm()
        self.assertEqual(dialog.result, set())

    def test_price_analysis_export_button_uses_selected_articles(self) -> None:
        from openpyxl import load_workbook

        tab = self.app.price_analysis_tab
        self.app.notebook.select(tab)
        tab.articles = {"A", "B"}
        tab.refresh()
        self.settle()
        self.assertEqual(str(tab.export_button.cget("state")), "normal")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Анализ цен.xlsx"
            with patch("ozon_app.price_analysis_ui.filedialog.asksaveasfilename", return_value=str(path)):
                tab.export_button.invoke()
            workbook = load_workbook(path, data_only=True)
            try:
                self.assertEqual(workbook.sheetnames, ["Анализ цен"])
                rows = list(workbook.active.values)[1:]
                self.assertEqual([row[0] for row in rows], ["A", "A", "B", "B"])
                self.assertEqual([row[2] for row in rows], [1, 2, 1, 2])
            finally:
                workbook.close()
        tab.articles.clear()
        tab.refresh()
        self.assertEqual(str(tab.export_button.cget("state")), "disabled")

    def assert_inside(self, child, parent) -> None:
        self.assertTrue(child.winfo_viewable(), str(child))
        self.assertGreater(child.winfo_width(), 1)
        self.assertGreaterEqual(child.winfo_rootx(), parent.winfo_rootx(), str(child))
        self.assertGreaterEqual(child.winfo_rooty(), parent.winfo_rooty(), str(child))
        self.assertLessEqual(
            child.winfo_rootx() + child.winfo_width(),
            parent.winfo_rootx() + parent.winfo_width(),
            str(child),
        )
        self.assertLessEqual(
            child.winfo_rooty() + child.winfo_height(),
            parent.winfo_rooty() + parent.winfo_height(),
            str(child),
        )

    def assert_groups_inside(self, toolbar, parent) -> None:
        self.assert_inside(toolbar, parent)
        for group in toolbar.groups:
            self.assert_inside(group, toolbar)
            for child in group.winfo_children():
                if child.winfo_manager():
                    self.assert_inside(child, group)

    def _button_texts(self, group) -> list[str]:
        return [
            str(child.cget("text"))
            for child in group.winfo_children()
            if child.winfo_class() == "TButton"
        ]

    def test_about_button_is_in_one_row_right_of_export(self) -> None:
        self.app.geometry("1540x920+0+0")
        self.settle()
        groups = self.app.header_actions.groups
        texts = [self._button_texts(group) for group in groups]
        self.assertEqual(texts[1:], [["Импортировать отчеты"], ["Экспорт в Excel"], ["О программе"]])
        self.assertEqual({group.winfo_y() for group in groups}, {0})
        self.assertGreater(groups[3].winfo_rootx(), groups[2].winfo_rootx() + groups[2].winfo_width())
        self.assert_groups_inside(self.app.header_actions, self.app.header_frame)
        self.assertLess(self.app.header_frame.winfo_height(), 110)

    def test_header_buttons_wrap_in_a_narrow_window(self) -> None:
        for width in (1000, 1180):
            with self.subTest(width=width):
                self.app.geometry(f"{width}x720+0+0")
                self.settle()
                self.assert_groups_inside(self.app.header_actions, self.app.header_frame)
                if width == 1000:
                    rows = {group.winfo_y() for group in self.app.header_actions.groups}
                    self.assertGreater(len(rows), 1)

    def test_report_list_shows_compact_labels_with_full_tooltip(self) -> None:
        self.settle()
        self.assertEqual(
            tuple(self.app.run_combo.cget("values")),
            ("№1 · Июль — проверено", "№2 · 02.08–31.08.2026"),
        )
        self.assertEqual(self.app.run_var.get(), "№2 · 02.08–31.08.2026")
        self.assertIn("Отчет Ozon за 02.08.2026–31.08.2026", self.app._run_combo_tooltip_text())
        self.app.run_var.set("№1 · Июль — проверено")
        self.app._on_run_selected()
        self.assertEqual(self.app.current_run_id, self.july_id)
        self.assertEqual(
            self.app._run_combo_tooltip_text(),
            "Отчет №1: Июль — проверено\nПериод: 03.07.2026–30.07.2026",
        )
        # The comparison lists keep the full names.
        self.assertIn(
            "№1 · Июль — проверено · 03.07.2026–30.07.2026",
            tuple(self.app.compare_first_combo.cget("values")),
        )

    def test_scenario_rows_wrap_so_reset_and_direction_stay_visible(self) -> None:
        self.app.notebook.select(self.app.scenario_tab)
        # Two reports make the counter as long as it gets in practice.
        self.app.overview_run_ids = {self.july_id, self.august_id}
        self.app.overview_selection_explicit = True
        self.app._refresh_active_report_views()
        self.assertIn("общий сценарий выбранных периодов", self.app.scenario_count_var.get())
        for width, height in ((1540, 920), (1180, 720)):
            for scale in (1.0, 0.9):
                with self.subTest(width=width, height=height, scale=scale):
                    self.app._apply_ui_scale(scale)
                    self.app.geometry(f"{width}x{height}+0+0")
                    self.settle()
                    tab = self.app.scenario_tab
                    self.assert_groups_inside(self.app.scenario_filters, tab)
                    self.assert_groups_inside(self.app.scenario_price_controls, tab)
                    self.assert_inside(self.app.scenario_reset_button, tab)
                    self.assert_inside(self.app.scenario_direction_combo, tab)
                    self.assertGreaterEqual(
                        self.app.scenario_tree.winfo_rooty(),
                        self.app.scenario_filters.winfo_rooty() + self.app.scenario_filters.winfo_height(),
                    )

    def test_planned_price_can_be_edited_directly_in_the_scenario_table(self) -> None:
        self.app.notebook.select(self.app.scenario_tab)
        self.app.run_var.set("№1 · Июль — проверено")
        self.app._on_run_selected()
        self.app.geometry("1540x920+0+0")
        self.settle()

        article = "A"
        before_profitability = self.app.scenario_tree.set(article, "profitability")
        self.app.scenario_tree.selection_set(article)
        self.assertEqual(self.app._start_scenario_price_edit(), "break")
        self.settle()

        editor = self.app._scenario_price_editor
        self.assertIsNotNone(editor)
        assert editor is not None
        self.assertGreaterEqual(editor.winfo_width(), 190)
        self.assertGreaterEqual(editor.winfo_height(), 34)
        self.assertEqual(self.app._scenario_price_editor_article, article)
        editor.delete(0, tk.END)
        editor.insert(0, "2500,50")
        self.assertEqual(self.app._commit_scenario_price_edit(), "break")
        self.settle()

        self.assertIsNone(self.app._scenario_price_editor)
        self.assertEqual(self.app.db.planned_prices(self.july_id), {article: 2500.5})
        self.assertEqual(self.app.scenario_tree.selection(), (article,))
        self.assertEqual(self.app.scenario_tree.set(article, "planned_price"), "2 500.50 ₽")
        self.assertNotEqual(
            self.app.scenario_tree.set(article, "profitability"),
            before_profitability,
        )

    def test_escape_cancels_inline_planned_price_edit(self) -> None:
        self.app.notebook.select(self.app.scenario_tab)
        self.app.run_var.set("№1 · Июль — проверено")
        self.app._on_run_selected()
        self.app.geometry("1540x920+0+0")
        self.settle()

        self.app.scenario_tree.selection_set("A")
        self.app._start_scenario_price_edit()
        self.settle()
        editor = self.app._scenario_price_editor
        self.assertIsNotNone(editor)
        assert editor is not None
        editor.delete(0, tk.END)
        editor.insert(0, "9999")
        self.assertEqual(self.app._cancel_scenario_price_edit(), "break")
        self.settle()

        self.assertIsNone(self.app._scenario_price_editor)
        self.assertEqual(self.app.db.planned_prices(self.july_id), {})
        self.assertEqual(self.app.scenario_tree.selection(), ("A",))

    def test_expanded_tables_keep_buttons_in_a_row_above_the_headings(self) -> None:
        self.app.geometry("1540x920+0+0")
        cases = (
            ("scenario", self.app.scenario_tab, self.app.scenario_tree, self.app._scenario_splitter),
            ("catalog", self.app.cost_catalog_tab, self.app.products_tree, self.app._catalog_splitter),
        )
        for key, tab, tree, splitter in cases:
            with self.subTest(table=key):
                self.app.notebook.select(tab)
                self.settle()
                mode = self.app._table_modes[key]
                self.assertFalse(hasattr(mode, "full_toolbar"))
                before = tree.winfo_height()
                mode.expand()
                self.settle()
                self.assertEqual(str(mode.fullscreen_button.cget("text")), EXPANDED_FULLSCREEN_TEXT)
                self.assertEqual(str(mode.detach_button.cget("text")), EXPANDED_DETACH_TEXT)
                self.assert_inside(mode.fullscreen_button, splitter.bar)
                self.assert_inside(mode.detach_button, splitter.bar)
                self.assertGreaterEqual(tree.winfo_rooty(), splitter.bar.winfo_rooty() + splitter.bar.winfo_height())
                self.assertGreater(tree.winfo_height(), before)
                if key == "scenario":
                    self.assertFalse(self.app.scenario_kpi_frame.winfo_viewable())
                mode.restore()
                self.settle()
                self.assertEqual(str(mode.fullscreen_button.cget("text")), NORMAL_FULLSCREEN_TEXT)
                self.assertEqual(str(mode.detach_button.cget("text")), NORMAL_DETACH_TEXT)
                if key == "scenario":
                    self.assertTrue(self.app.scenario_kpi_frame.winfo_viewable())

    def test_profitability_labels_in_tables_and_cards(self) -> None:
        self.app.run_var.set("№1 · Июль — проверено")
        self.app._on_run_selected()
        self.settle()
        tree = self.app.overview_tree
        self.assertEqual(tree.set("D", "profitability"), NO_SALES_TEXT)
        self.assertEqual(tree.set("C", "profitability"), NO_COST_TEXT)
        self.assertTrue(tree.set("A", "profitability").endswith("%"))
        self.assertEqual(self.app.scenario_tree.set("D", "profitability"), NO_SALES_TEXT)
        self.assertEqual(self.app.scenario_tree.set("C", "profitability"), NO_COST_TEXT)
        self.assertTrue(self.app.kpi_vars["profitability"].get().endswith("%"))
        self.assertTrue(self.app.kpi_vars["report_total_profitability"].get().endswith("%"))
        self.assertEqual(
            self.app.kpi_vars["report_total_combined"].get(),
            f"{self.app.kpi_vars['report_total'].get()} · {self.app.kpi_vars['report_total_profitability'].get()}",
        )

    def test_every_overview_card_has_a_formula_tooltip(self) -> None:
        self.settle()
        cards = {
            **self.app.kpi_cards,
            **{f"share:{key}": card for key, card in self.app.revenue_share_kpi_cards.items()},
            **{f"category:{key}": card for key, card in self.app.category_kpi_cards.items()},
        }
        self.assertEqual(len(cards), 17)
        self.assertEqual(sorted(self.app.overview_card_tooltips), sorted(cards))
        help_text = help_plain_text(OVERVIEW_HELP_CONTENT)
        for key, tooltip in self.app.overview_card_tooltips.items():
            with self.subTest(card=key):
                self.assertIs(tooltip.widget, cards[key])
                first_line = tooltip.text().splitlines()[0]
                self.assertIn(first_line, help_text)
        tooltip = self.app.overview_card_tooltips["share:points"]
        tooltip.show(10, 10)
        self.settle()
        self.assertIsNotNone(tooltip.tipwindow)
        tooltip.hide()
        self.assertIsNone(tooltip.tipwindow)
        titles = [
            str(child.cget("text"))
            for child in self.app.revenue_share_kpi_cards["points"].winfo_children()
            if child.winfo_class() == "TLabel" and str(child.cget("text"))
        ]
        self.assertIn(POINTS_CARD_TITLE, titles)

    def test_catalog_warning_is_permanent_and_button_only_with_missing_rows(self) -> None:
        self.app.notebook.select(self.app.cost_catalog_tab)
        self.settle()
        frame = self.app.cost_catalog_warning_frame
        self.assertTrue(frame.winfo_viewable())
        self.assertEqual(str(self.app.cost_catalog_warning_button.cget("text")), SHOW_SKIPPED_ROWS_TEXT)
        self.assertIn("0 ₽: 1", self.app.cost_catalog_warning_var.get())
        self.assert_inside(self.app.cost_catalog_warning_button, self.app.cost_catalog_tab)

        self.app.db.save_product(Product("C", "Подарочный набор", 90, 10, category="Декор"), source="Тест")
        self.app.refresh_products()
        self.settle()
        self.assertFalse(frame.winfo_ismapped())
        self.assertEqual(self.app.cost_catalog_warning_var.get(), "")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Справочник.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["Артикул", "Наименование", "Полная себестоимость, руб.", "Трудозатраты, руб."])
            sheet.append(["A", "Кружка", 1000, 400])
            sheet.append(["N", "Новинка", None, None])
            workbook.save(path)
            workbook.close()
            products_before = self.app.db.list_products()
            with patch("ozon_app.ui.filedialog.askopenfilename", return_value=str(path)), patch(
                "ozon_app.ui.messagebox.showerror"
            ) as error:
                self.app.import_product_catalog()
            error.assert_called_once()
        self.settle()
        # The import rule is unchanged: the catalog stays as it was.
        self.assertEqual(self.app.db.list_products(), products_before)
        self.assertTrue(frame.winfo_viewable())
        self.assertIn("«Справочник.xlsx» не загружен", self.app.cost_catalog_warning_var.get())
        with patch("ozon_app.cost_catalog_tab.messagebox.showwarning") as warning:
            self.app.show_cost_catalog_warnings()
        message = warning.call_args.args[1]
        self.assertIn("Строка 3, артикул N: не заполнена полная себестоимость", message)


if __name__ == "__main__":
    unittest.main()

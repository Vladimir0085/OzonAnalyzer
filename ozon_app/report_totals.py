from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from .help_content import (
    CATEGORY_CARD_HELP,
    OVERVIEW_CARD_HELP,
    REVENUE_SHARE_CARD_HELP,
    card_tooltip_text,
)
from .overview_column_settings import OverviewColumnSettingsOZPriceAnalyzerApp
from .price_analysis_ui import PriceAnalysisTab
from .price_monitor_ui import PriceMonitor
from .browser_prices_ui import BrowserPricesTab
from .seller_sync_ui import SellerSyncPanel
from .tab_labels import TAB_TITLES
from .demand_schedule import ScheduleBusy, lock
from .ui import _money, _percent, _profitability_text
from .widget_tooltips import HoverTooltip


POINTS_CARD_TITLE = "Баллы Ozon (доход)"


def report_total_value(calculation) -> float:
    """Чистая прибыль от деятельности: товары после налога + нераспределённые − налог с них."""
    return float(calculation.report_net_profit)


def report_total_profitability(calculation) -> float:
    """Чистая прибыль от деятельности, делённая на себестоимость проданного."""
    cost_sold = float(calculation.totals()["cost_sold"])
    return report_total_value(calculation) / cost_sold if cost_sold else 0.0


def report_total_profitability_text(calculation) -> str:
    """Activity profitability, or «Нет продаж» / «Нет себестоимости» without a denominator."""
    totals = calculation.totals()
    return _profitability_text(
        report_total_profitability(calculation),
        units=totals["units"],
        cost_sold=totals["cost_sold"],
    )


def overview_revenue_kpi_values(calculation) -> dict[str, str]:
    """Format paired monetary and relative KPIs for the Overview tab."""
    amounts = calculation.revenue_amounts()
    shares = calculation.revenue_shares()
    return {
        "commission": f"{_money(amounts['commission'])} · {_percent(shares['commission_share'])}",
        "logistics": f"{_money(amounts['logistics'])} · {_percent(shares['logistics_share'])}",
        "points": f"{_money(amounts['points'])} · {_percent(shares['points_share'])}",
        "net_margin": _percent(shares["net_margin"]),
    }


class ReportTotalsOZPriceAnalyzerApp(OverviewColumnSettingsOZPriceAnalyzerApp):
    """Report totals, revenue shares and configurable report-table columns."""

    def __init__(self, *args, **kwargs) -> None:
        self._ceiling_scan_db = None
        super().__init__(*args, **kwargs)
        self.ceiling_price_history_tab.attach_monitor(self.price_monitor)
        self.price_monitor.on_change = self._refresh_ozon_controls
        self._install_report_total_kpi()
        self._install_revenue_share_kpis()
        self._install_overview_card_tooltips()
        self._clarify_financial_headings()
        # Именно этот класс запускает main.py. Подключаем общий менеджер
        # подсказок заголовков, иначе он создавался только в неиспользуемом
        # больше классе-обёртке FullColumnHeadings... и подсказки не появлялись.
        from .heading_tooltips import _HeadingTooltipManager
        self._heading_tooltips = _HeadingTooltipManager(self)
        self.after_idle(self._heading_tooltips.fit_all)
        self.after_idle(self._refresh_report_total_kpi)
        self.after_idle(self._refresh_revenue_share_kpis)

    def _apply_ui_scale(self, factor: float) -> None:
        super()._apply_ui_scale(factor)
        if hasattr(self, "_heading_tooltips"):
            self.after_idle(self._heading_tooltips.fit_all)

    def _build_ui(self) -> None:
        super()._build_ui()
        self.price_monitor = PriceMonitor(self)
        # On upgrade we can still forecast tomorrow from today's actual confirmations.
        from .profit_forecast import seed_today
        try:
            seed_today(self.db, self.price_monitor.account_id)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Не удалось начать архив прогнозов")
        self.seller_sync_panel = SellerSyncPanel(self, self.price_monitor)
        self.seller_sync_panel.grid(row=2, column=0, sticky="ew", pady=(3, 8))
        self.price_analysis_tab = PriceAnalysisTab(self)
        self.notebook.insert(self.comparison_tab, self.price_analysis_tab, text=TAB_TITLES["price_analysis"])
        self.browser_prices_tab = BrowserPricesTab(self)
        self.notebook.insert(self.comparison_tab, self.browser_prices_tab, text=TAB_TITLES["browser_prices"])
        self.notebook.bind("<<NotebookTabChanged>>", self.price_analysis_tab.on_tab_changed, add="+")
        group = self.overview_filters.add_group()
        ttk.Button(
            group, text="История предельных цен…", style="Compact.TButton",
            command=self._open_overview_ceiling_price_history,
        ).grid(row=0, column=0)

    def _build_sources_tab(self) -> None:
        super()._build_sources_tab()
        actions = ttk.Frame(self.sources_tab)
        actions.grid(row=0, column=0, sticky="e", pady=(10, 8))
        ttk.Button(actions, text="Скачать отдельный файл…", command=self.open_seller_report_download).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="К обновлениям Ozon…", command=self._open_ozon_update).pack(side="left")

    def _with_idle_storage(self, action):
        scheduler = self.seller_sync_panel.scheduler
        try:
            with lock(scheduler.home / "activity.lock"):
                before = self.service
                action()
                if self.service is not before and self.price_monitor.credentials:
                    # Rebind before releasing the old location to the worker.
                    profile = scheduler.profile()
                    if profile:
                        from .demand_schedule import Plan
                        scheduler.save(Plan(**profile["plan"]), only_bind=True)
        except ScheduleBusy:
            messagebox.showinfo("Хранилище", "Идёт обновление Ozon. Повторите после его окончания.", parent=self)

    def choose_storage_folder(self):
        self._with_idle_storage(super().choose_storage_folder)

    def restore_application_backup(self):
        self._with_idle_storage(super().restore_application_backup)

    def _open_ozon_update(self) -> None:
        self.notebook.select(self.settings_host)

    def _refresh_ozon_controls(self) -> None:
        # The completed order sync can refine the period basis without importing
        # a new financial report. Reload it before rendering either price view.
        if self.current_run_id is not None and self.overview_calculation is not None:
            try:
                self.current_calculation = self.db.load_calculation(self.current_run_id)
            except KeyError:
                # A newer financial report replaced the selection in the background.
                self.refresh_runs()
            else:
                self._refresh_overview_calculation()
        self.price_analysis_tab.prices_changed()
        self._refresh_ceiling_price_history()
        self.seller_sync_panel.render()
        if hasattr(self, "optimal_price_tab"):
            self.optimal_price_tab.refresh()
        if hasattr(self, "forecast_tab") and self.forecast_tab.winfo_ismapped():
            self.forecast_tab.refresh()
        if hasattr(self, "price_ladder_tab") and self.price_ladder_tab.editor is None:
            self.price_ladder_tab.refresh(stamp=False)

    def open_seller_report_download(self) -> None:
        from .seller_reports_ui import SellerReportsDialog

        if self.seller_sync_panel.busy:
            return
        dialog = getattr(self, "_seller_reports_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
        else:
            self._seller_reports_dialog = SellerReportsDialog(self)

    def _open_overview_ceiling_price_history(self) -> None:
        selection = self.overview_tree.selection()
        run_id = self.overview_calculation.run_id if self.overview_calculation is not None else None
        self.open_ceiling_price_history(selection[0] if selection else "", run_id)

    def refresh_runs(self) -> None:
        super().refresh_runs()
        self.price_analysis_tab.set_runs(self.overview_runs)
        if hasattr(self, "ceiling_price_history_tab"):
            self._refresh_ceiling_price_history()
        if self._ceiling_scan_db is not self.db:
            pending = iter(self.db.pending_ceiling_price_run_ids())
            first = next(pending, None)
            if first is not None:
                self._ceiling_scan_db = self.db
                self.after(30, self._backfill_ceiling_price, self.db, first, pending)

    def _refresh_after_catalog_change(self) -> None:
        super()._refresh_after_catalog_change()
        self.price_analysis_tab.set_runs(self.overview_runs)

    def _backfill_ceiling_price(self, db, run_id, pending) -> None:
        if db is not self.db:
            return
        self.service.backfill_ceiling_prices(run_id)
        next_run_id = next(pending, None)
        if next_run_id is not None:
            self.after(30, self._backfill_ceiling_price, db, next_run_id, pending)
            return
        # Refresh the price displays after reading the archived workbooks.
        if self.current_run_id is not None:
            self.select_run(self.current_run_id)
        self.price_analysis_tab.set_runs(self.overview_runs)
        self._refresh_ceiling_price_history()

    def _preview_theme(self, _event=None) -> None:
        super()._preview_theme(_event)
        self.price_analysis_tab.draw()

    def _install_report_total_kpi(self) -> None:
        self.kpi_frame.columnconfigure(6, weight=1)
        for child in self.kpi_frame.winfo_children():
            try:
                info = child.grid_info()
                if int(info.get("row", -1)) in (0, 2):
                    child.grid_configure(columnspan=7)
            except (TypeError, ValueError):
                continue

        self.kpi_vars["report_total"] = self.kpi_vars.get("report_total") or tk.StringVar(
            master=self,
            value="—",
        )
        self.kpi_vars["report_total_profitability"] = self.kpi_vars.get(
            "report_total_profitability"
        ) or tk.StringVar(master=self, value="—")
        self.kpi_vars["report_total_combined"] = tk.StringVar(master=self, value="—")
        card = ttk.Frame(self.kpi_frame, style="Card.TFrame", padding=(5, 1))
        card.grid(row=1, column=6, sticky="nsew", padx=(5, 0))
        card.columnconfigure(1, weight=1)
        if hasattr(self, "kpi_cards"):
            self.kpi_cards["report_total"] = card
        ttk.Label(
            card,
            text="Чистая прибыль от деятельности",
            style="OverviewCardMuted.TLabel",
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            card,
            textvariable=self.kpi_vars["report_total_combined"],
            style="OverviewKpi.TLabel",
        ).grid(row=0, column=1, sticky="e", padx=(8, 0))

    def _install_revenue_share_kpis(self) -> None:
        for child in self.kpi_frame.winfo_children():
            try:
                row = int(child.grid_info().get("row", -1))
            except (TypeError, ValueError):
                continue
            if row == 2:
                child.grid_configure(row=3)
            elif row == 3:
                child.grid_configure(row=4)

        share_frame = ttk.Frame(self.kpi_frame)
        share_frame.grid(row=2, column=0, columnspan=7, sticky="ew", pady=(1, 0))
        for column in range(4):
            share_frame.columnconfigure(column, weight=1)

        self.revenue_share_kpi_vars = {}
        self.revenue_share_kpi_cards: dict[str, ttk.Frame] = {}
        cards = (
            ("commission", "Комиссия Ozon"),
            ("logistics", "Логистика"),
            # Ozon's compensation of the buyer discount is the seller's income.
            ("points", POINTS_CARD_TITLE),
            ("net_margin", "Чистая прибыль, %"),
        )
        for index, (key, title) in enumerate(cards):
            variable = tk.StringVar(master=self, value="—")
            self.revenue_share_kpi_vars[key] = variable
            card = ttk.Frame(share_frame, style="Card.TFrame", padding=(5, 1))
            card.columnconfigure(1, weight=1)
            self.revenue_share_kpi_cards[key] = card
            card.grid(
                row=0,
                column=index,
                sticky="nsew",
                padx=(0 if index == 0 else 5, 0 if index == len(cards) - 1 else 5),
            )
            ttk.Label(card, text=title, style="OverviewCardMuted.TLabel").grid(
                row=0, column=0, sticky="w"
            )
            ttk.Label(card, textvariable=variable, style="OverviewKpi.TLabel").grid(
                row=0, column=1, sticky="e", padx=(8, 0)
            )

    def _install_overview_card_tooltips(self) -> None:
        """Show the formula from «Справка» when hovering over any Overview card."""
        self.overview_card_tooltips: dict[str, HoverTooltip] = {}
        groups = (
            ("", getattr(self, "kpi_cards", {}), OVERVIEW_CARD_HELP),
            ("share:", getattr(self, "revenue_share_kpi_cards", {}), REVENUE_SHARE_CARD_HELP),
            ("category:", getattr(self, "category_kpi_cards", {}), CATEGORY_CARD_HELP),
        )
        for prefix, cards, card_help in groups:
            for key, card in cards.items():
                if key in card_help:
                    self.overview_card_tooltips[prefix + key] = HoverTooltip(
                        card, card_tooltip_text(card_help[key])
                    )

    def _clarify_financial_headings(self) -> None:
        self.overview_tree.heading("profit_unit", text="Финрезультат Ozon на ед.")
        self.overview_tree.heading(
            "profit_total",
            text="Финрезультат Ozon до с/с и налога",
        )
        self.scenario_tree.heading("profit", text="Прибыль до себестоимости")
        if hasattr(self, "_heading_tooltips"):
            self.after_idle(self._heading_tooltips.fit_all)

    def _populate_overview(self) -> None:
        super()._populate_overview()
        self._refresh_report_total_kpi()
        self._refresh_revenue_share_kpis()

    def _refresh_report_total_kpi(self) -> None:
        variable = self.kpi_vars.get("report_total")
        profitability_variable = self.kpi_vars.get("report_total_profitability")
        combined_variable = self.kpi_vars.get("report_total_combined")
        if variable is None or profitability_variable is None or combined_variable is None:
            return
        calculation = self.overview_calculation
        if calculation is None:
            variable.set("—")
            profitability_variable.set("—")
            combined_variable.set("—")
            return
        variable.set(_money(report_total_value(calculation)))
        profitability_variable.set(report_total_profitability_text(calculation))
        # Same inline format as «Комиссия Ozon»: amount · profitability.
        combined_variable.set(f"{variable.get()} · {profitability_variable.get()}")

    def _refresh_revenue_share_kpis(self) -> None:
        variables = getattr(self, "revenue_share_kpi_vars", None)
        if not variables:
            return
        calculation = self.overview_calculation
        if calculation is None:
            for variable in variables.values():
                variable.set("—")
            return
        values = overview_revenue_kpi_values(calculation)
        for key, variable in variables.items():
            variable.set(values[key])


def run_app() -> None:
    from .single_instance import launch_single_instance

    launch_single_instance(ReportTotalsOZPriceAnalyzerApp)

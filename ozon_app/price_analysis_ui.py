from __future__ import annotations

import tkinter as tk
from datetime import date
from tkinter import filedialog, messagebox, ttk

from .analysis_price_history import AnalysisPrices
from .competitor_chart import CompetitorPricePoint, competitor_price_history
from .models import RunSummary
from .order_demand import ORDER_LABEL, OrderDemand, order_account
from .order_demand_points import demand_points
from .price_analysis import (
    CEILING_PRICE_LABEL,
    METRICS,
    PRICE_LABEL,
    SITE_PRICE_LABEL,
    with_price_checks,
    PriceAnalysisPoint,
    axis_bounds,
    build_price_analysis_points,
)
from .price_analysis_export import export_order_demand, export_price_analysis
from .ui import (
    TREND_PERIOD_ALL,
    TREND_PERIOD_SELECT,
    HistoryYearFilterDialog,
    _current_year_period_label,
    _filter_runs_by_years,
    _money,
    _number,
    _optional_money,
    _optional_percent,
    _run_years,
    _short_period,
    _trend_period_label,
)
from .ui_containers import WrappingToolbar


CHART_METRICS = METRICS | {ORDER_LABEL: "ordered"}
COMPETITOR_COMPARISON_LABEL = "Конкуренты Ozon, ₽/шт."
PRICE_TYPES = {PRICE_LABEL: "price", CEILING_PRICE_LABEL: "ceiling_price", SITE_PRICE_LABEL: "site_price",
               COMPETITOR_COMPARISON_LABEL: "competitor_comparison"}


class PriceAnalysisTab(ttk.Frame):
    def __init__(self, app):
        super().__init__(app.notebook, padding=4)
        self.app = app
        self.runs: list[RunSummary] = []
        self.articles: set[str] = set()
        self.points: list[PriceAnalysisPoint] = []
        self.chart_points: list[PriceAnalysisPoint] = []
        self.competitor_points: list[CompetitorPricePoint] = []
        self.prices: AnalysisPrices | None = None
        self.orders = None
        self.row_runs = {}
        self.markers: list[tuple[float, float, PriceAnalysisPoint]] = []
        self.comparison_markers: list[tuple[float, float, CompetitorPricePoint, str]] = []
        self.period_mode = "all"
        self.years: set[int] | None = None
        self.history_dirty = True

        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=3)
        self.rowconfigure(3, weight=2)
        toolbar = WrappingToolbar(self)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(4, 6))
        products = toolbar.add_group()
        self.products_text = tk.StringVar(master=self, value="Выбрать товары…")
        self.products_button = ttk.Button(
            products, textvariable=self.products_text, command=self.choose_products, state="disabled",
        )
        self.products_button.grid(row=0, column=0, padx=(0, 12))
        period = toolbar.add_group()
        ttk.Label(period, text="Период:").grid(row=0, column=0, padx=(0, 6))
        self.period_var = tk.StringVar(master=self, value=TREND_PERIOD_ALL)
        self.period_combo = ttk.Combobox(
            period, textvariable=self.period_var, state="readonly", width=24,
            values=(TREND_PERIOD_ALL, _current_year_period_label(), TREND_PERIOD_SELECT),
        )
        self.period_combo.grid(row=0, column=1, padx=(0, 12))
        self.period_combo.bind("<<ComboboxSelected>>", self.choose_period)
        price_kind = toolbar.add_group()
        ttk.Label(price_kind, text="Цена").grid(row=0, column=0, padx=(0, 6))
        self.price_var = tk.StringVar(master=self, value=CEILING_PRICE_LABEL)
        self.price_combo = ttk.Combobox(
            price_kind, textvariable=self.price_var, state="readonly", values=tuple(PRICE_TYPES), width=23,
        )
        self.price_combo.grid(row=0, column=1, padx=(0, 12))
        self.price_combo.bind("<<ComboboxSelected>>", lambda _event: self.draw())
        metric = toolbar.add_group()
        ttk.Label(metric, text="Сравнить с:").grid(row=0, column=0, padx=(0, 6))
        self.metric_var = tk.StringVar(master=self, value=next(iter(METRICS)))
        self.metric_combo = ttk.Combobox(
            metric, textvariable=self.metric_var, state="readonly", width=24, values=(ORDER_LABEL, *METRICS),
        )
        self.metric_combo.grid(row=0, column=1, padx=(0, 12))
        self.metric_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        view = toolbar.add_group()
        self.view_var = tk.StringVar(master=self, value="time")
        for column, (value, title) in enumerate((("time", "По периодам"), ("scatter", "Связь с ценой"))):
            button = ttk.Radiobutton(view, text=title, value=value, variable=self.view_var, command=self.draw)
            button.grid(row=0, column=column, padx=(0, 6))
            if value == "scatter":
                self.scatter_button = button

        export = toolbar.add_group()
        self.export_button = ttk.Button(
            export, text="Выгрузить XLSX", command=self.export, state="disabled",
        )
        self.export_button.grid(row=0, column=0, padx=(0, 6))

        footer = ttk.Frame(self)
        footer.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        self.chart_note = tk.StringVar(master=self)
        ttk.Label(footer, textvariable=self.chart_note, style="Muted.TLabel").pack(side="left")
        ttk.Button(
            footer, text="История предельных цен…", command=self.open_ceiling_price_history,
        ).pack(side="right")
        ttk.Button(footer, text="По дате заказа…", command=self.open_order_analysis).pack(side="right", padx=6)
        ttk.Button(footer, text="Влияние цены конкурента…", command=self.open_competitor_impact).pack(side="right", padx=6)
        self.order_window = None
        self.impact_window = None
        self.canvas = tk.Canvas(self, height=270, highlightthickness=1, bd=0)
        self.canvas.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        self.canvas.bind("<Configure>", lambda _event: self.draw())
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", lambda _event: self.canvas.delete("tooltip"))

        self.tree = app._create_tree(
            self, ["run", "period", "price", "ceiling_price", "site", "checked", "units", "net_profit", "profitability",
                   "source", "site_checked"],
            ["№ отчёта", "Период / проверка", PRICE_LABEL, CEILING_PRICE_LABEL, SITE_PRICE_LABEL,
             "Проверка продавца", *METRICS, "Источник предельной цены", "Проверка сайта"], row=3,
            widths=[75, 185, 155, 145, 150, 150, 125, 135, 110, 200, 150], height=6,
        )

        self.order_tree = app._create_tree(
            self, ["day", "ordered", "orders", "delivered", "cancelled", "open", "coverage", "seller", "site", "checked", "site_checked"],
            ["Дата заказа", ORDER_LABEL, "Заказов", "Доставлено, шт.", "Отменено, шт.", "В работе, шт.", "Полнота данных",
             CEILING_PRICE_LABEL, SITE_PRICE_LABEL, "Проверка продавца", "Проверка сайта"], row=3,
            widths=[110, 125, 85, 130, 120, 115, 245, 145, 150, 155, 155], height=6)
        self.tree.master.tkraise()

    @property
    def order_view(self):
        return self.metric_var.get() == ORDER_LABEL

    def _orders(self):
        if self.orders is None:
            self.orders = OrderDemand.read(self.app.db, self.app.price_monitor.account_id)
        return self.orders

    def _products(self):
        return self._orders().products(self.app.db, self._history().products(self.app.db))

    def orders_changed(self):
        self.orders = None
        self.history_dirty = True
        self.products_button.configure(state="normal" if self.runs or order_account(
            self.app.db, self.app.price_monitor.account_id) else "disabled")
        self.on_tab_changed()

    def open_order_analysis(self) -> None:
        from .order_analysis_ui import OrderAnalysisWindow

        if (self.order_window is not None and self.order_window.winfo_exists() and
                self.order_window.account != order_account(self.app.db, self.app.price_monitor.account_id)):
            self.order_window.destroy()
        if self.order_window is None or not self.order_window.winfo_exists():
            article = next(iter(self.articles)) if len(self.articles) == 1 else ""
            self.order_window = OrderAnalysisWindow(self.app, article)
        else:
            self.order_window.lift()
            self.order_window.load()

    def open_competitor_impact(self) -> None:
        from .competitor_price_impact_ui import CompetitorImpactWindow
        account = self.app.price_monitor.account_id
        if (self.impact_window is not None and self.impact_window.winfo_exists()
                and self.impact_window.account != account):
            self.impact_window.destroy()
        if self.impact_window is None or not self.impact_window.winfo_exists():
            self.impact_window = CompetitorImpactWindow(self.app, self.articles)
        else:
            self.impact_window.articles = set(self.articles)
            self.impact_window.lift()
            self.impact_window.load()

    def open_ceiling_price_history(self) -> None:
        article = next(iter(self.articles)) if len(self.articles) == 1 else ""
        selection = () if self.order_view else self.tree.selection()
        self.app.open_ceiling_price_history(article, self.row_runs.get(selection[0]) if selection else None)

    def set_runs(self, runs: list[RunSummary]) -> None:
        self.runs = [run for run in runs if not getattr(run, "incomplete", False)]
        self.prices_changed()

    def prices_changed(self) -> None:
        self.prices = None
        self.orders_changed()

    def _history(self) -> AnalysisPrices:
        if self.prices is None:
            self.prices = AnalysisPrices.read(self.app.db, self.app.price_monitor.account_id)
        return self.prices

    def on_tab_changed(self, _event=None) -> None:
        if self.app.notebook.select() == str(self):
            if self.history_dirty:
                self.refresh()
            else:
                self.draw()

    def choose_products(self) -> None:
        products = self._products()
        if not products:
            return
        dialog = ProductSelectionDialog(self.app, products, self.articles)
        self.wait_window(dialog)
        if dialog.result is not None:
            self.articles = dialog.result
            self.refresh()

    def export(self) -> None:
        available = self._products()
        products = {article: name for article, name in available.items() if article in self.articles}
        runs = _filter_runs_by_years(self.runs, self._selected_years())
        if not products:
            return
        destination = filedialog.asksaveasfilename(
            title="Выгрузить анализ цен",
            initialdir=str(self.app.service.paths["exports"]),
            initialfile="Заказы_по_дням_Ozon.xlsx" if self.order_view else "Анализ_цен_Ozon.xlsx",
            defaultextension=".xlsx",
            filetypes=[("Книга Excel", "*.xlsx")],
            parent=self,
        )
        if not destination:
            return
        try:
            if self.order_view:
                path = export_order_demand(destination, products, self._orders(), self._history(), self._selected_years())
            else:
                path = export_price_analysis(
                    destination, runs, products, self.app.db.load_calculation, self.app.run_number_by_id,
                    self._history(), self._selected_years(),
                )
        except (OSError, ValueError) as error:
            messagebox.showerror("Выгрузка анализа цен", str(error), parent=self)
            return
        self.app.status_var.set(f"Анализ цен сохранён: {path}")

    def choose_period(self, _event=None) -> None:
        selection = self.period_var.get()
        if selection == TREND_PERIOD_ALL:
            self.period_mode, self.years = "all", None
        elif selection == _current_year_period_label():
            self.period_mode, self.years = "current", None
        elif selection == TREND_PERIOD_SELECT:
            years = sorted(self._orders().years() | self._history().years() | {year for run in self.runs for year in _run_years(run)})
            if years:
                dialog = HistoryYearFilterDialog(
                    self.app, years, self._selected_years(), title="Период анализа цены по годам",
                )
                self.wait_window(dialog)
                if not dialog.cancelled:
                    self.years = dialog.selected_years
                    self.period_mode = "all" if self.years is None else "custom"
        self.refresh()

    def _selected_years(self) -> set[int] | None:
        return {date.today().year} if self.period_mode == "current" else self.years

    def refresh(self) -> None:
        selected_years = self._selected_years()
        self.period_var.set(_trend_period_label(self.period_mode, selected_years))
        runs = _filter_runs_by_years(self.runs, selected_years)
        if self.articles:
            self.articles.intersection_update(self._products())
        label = "Выбрать товары…"
        if len(self.articles) == 1:
            label = f"Товар: {next(iter(self.articles))}"
        elif self.articles:
            label = f"Выбрано товаров: {len(self.articles)}"
        self.products_text.set(label)
        history = self._history()
        article = next(iter(self.articles)) if len(self.articles) == 1 else None
        self.competitor_points = competitor_price_history(self.app.db, article, selected_years) if article else []
        options = (CEILING_PRICE_LABEL, SITE_PRICE_LABEL) if self.order_view else tuple(PRICE_TYPES)
        self.price_combo.configure(values=options, state="disabled" if self.order_view and not article else "readonly")
        if self.price_var.get() not in options:
            self.price_var.set(CEILING_PRICE_LABEL)
        self.row_runs.clear()
        if self.order_view:
            self.order_tree.master.tkraise()
            self.refresh_orders(history, article, selected_years)
            return
        self.tree.master.tkraise()
        reports = build_price_analysis_points(runs, self.articles, self.app.db.load_calculation, history)
        self.points, self.chart_points = with_price_checks(reports, history, article, selected_years)
        active_book = history.journals.get(history.active)
        has_checks = active_book and any(next(active_book.visible_events(a, selected_years), None)
                                         for a in self.articles)
        self.export_button.configure(state="normal" if self.articles and (reports or has_checks) else "disabled")
        self.history_dirty = False
        self.tree.delete(*self.tree.get_children())
        self.row_runs.clear()
        for i, point in enumerate(self.points):
            item = str(point.run_id) if point.run_id is not None else f"check:{i}"
            self.row_runs[item] = point.run_id
            self.tree.insert("", "end", iid=item, values=(
                self.app._run_number(point.run_id) if point.run_id is not None else "—", point.period,
                _optional_money(point.price), _optional_money(point.ceiling_price), _optional_money(point.site_price),
                point.seller_checked or "—", _number(point.units) if point.units is not None else "—",
                _optional_money(point.net_profit), _optional_percent(point.profitability), point.source or "—",
                point.site_checked or "—",
            ))
        self.draw()

    def refresh_orders(self, history, article, years):
        orders = self._orders()
        days = orders.days(self.articles, years)
        self.points, self.chart_points = demand_points(days, history, orders.account, article)
        self.export_button.configure(state="normal" if days else "disabled")
        self.order_tree.delete(*self.order_tree.get_children())
        for point in self.points:
            d = point.demand
            self.order_tree.insert("", "end", values=(point.period,
                *(n if n is not None else "—" for n in (d.units, d.orders, d.delivered, d.cancelled, d.open)),
                d.coverage, _optional_money(point.ceiling_price), _optional_money(point.site_price),
                point.seller_checked or "—", point.site_checked or "—"))
        self.history_dirty = False
        self.draw()

    def draw(self) -> None:
        price_label = self.price_var.get()
        price_field = PRICE_TYPES[price_label]
        disable_scatter = self.order_view or price_field in ("site_price", "competitor_comparison")
        self.scatter_button.configure(state="disabled" if disable_scatter else "normal")
        if disable_scatter and self.view_var.get() == "scatter":
            self.view_var.set("time")
        if self.order_view:
            note = ("Заказано по дню принятия, включая отмены. Пустой ромб — неполный день. "
                    + ("Цена — по проверкам Ozon." if len(self.articles) <= 1 else "Для графика цены выберите один товар."))
        elif price_field == "competitor_comparison":
            note = ("Подтверждённые московские цены Ozon с банками, приведённые к 1 шт. "
                    "по количеству в упаковке. Для сравнения выберите один товар.")
        elif price_field == "price":
            note = "Средняя цена учитывает выручку с баллами и возвраты."
        elif self.view_var.get() == "scatter":
            note = "Итоги отчёта за период. Результат заказов по одной цене — «По дате заказа…»."
        elif len(self.articles) > 1:
            note = "Цена на конец периода, взвешена по проданным штукам. Проверки по времени — для одного товара."
        else:
            note = "Цена в таблице — на конец периода. Продажи и прибыль — за весь отчёт."
        self.chart_note.set(note)
        canvas = self.canvas
        colors = self.app.colors
        canvas.delete("all")
        canvas.configure(background=colors["surface"], highlightbackground=colors["border"])
        self.markers.clear()
        self.comparison_markers.clear()
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 280 or height < 140:
            return

        metric_label = self.metric_var.get()
        metric = CHART_METRICS[metric_label]
        if price_field == "competitor_comparison":
            if len(self.articles) != 1:
                message = "Для сравнения с конкурентами выберите один товар."
            elif not self.competitor_points:
                message = "Нет подтверждённых цен конкурентов за выбранный период. Проверьте карточки на вкладке «Цены конкурентов»."
            else:
                self._draw_competitor_comparison(metric, metric_label, width, height)
                return
            canvas.create_text(width / 2, height / 2, text=message, fill=colors["muted"], width=width - 32)
            return
        scatter = self.view_var.get() == "scatter"
        points = (self.chart_points if price_field != "price" else [p for p in self.points if p.run_id is not None])
        if scatter:
            points = [p for p in self.points if p.run_id is not None and getattr(p, price_field) is not None
                      and getattr(p, metric) is not None and
                      (price_field == "price" or (price_field == "ceiling_price" and p.comparable))]
            # A website snapshot is never the amount actually paid for orders in a report.
        if not points:
            message = "Нет отчётов для выбранных товаров и периода"
            if not self.articles:
                message = "Выберите один или несколько товаров"
            elif self.order_view:
                message = "Нет заказов или проверенных дней. В «Настройках» нажмите «Обновить цены и заказы»."
            elif len(self.articles) > 1 and not self.points:
                message = "Для средней по товарам нужны продажи. Выберите один товар, чтобы увидеть проверки цен."
            elif scatter and self.points:
                message = ("Проверки цены не связаны со всеми продажами периода. Откройте «По дате заказа…»."
                               if price_field != "price" else "Нет сопоставимых продаж за выбранный период")
            canvas.create_text(width / 2, height / 2, text=message, fill=colors["muted"], width=width - 32)
            return

        left, right, top, bottom = 92, width - (32 if scatter else 98), 43, height - 56
        prices = [getattr(point, price_field) for point in points if getattr(point, price_field) is not None]
        values = [getattr(point, metric) for point in points if getattr(point, metric) is not None]
        price_min, price_max = axis_bounds(prices)
        value_min, value_max = axis_bounds(values, include_zero=metric != "profitability")
        price_color, metric_color = colors["accent"], colors["positive"]
        if not self.order_view or prices:
            canvas.create_text(left, 19, text=metric_label if scatter else f"●  {price_label}",
                               fill=metric_color if scatter else price_color, anchor="w")
        if not scatter:
            canvas.create_text(right, 19, text=f"◆  {metric_label}", fill=metric_color, anchor="e")
        for index in range(5):
            ratio = index / 4
            y = top + (bottom - top) * ratio
            canvas.create_line(left, y, right, y, fill=colors["border"], dash=(2, 4))
            value_tick = value_max - (value_max - value_min) * ratio
            price_tick = price_max - (price_max - price_min) * ratio
            x = left + (right - left) * ratio
            if scatter:
                if values:
                    canvas.create_text(left - 8, y, text=_tick(value_tick, metric), fill=metric_color, anchor="e")
                canvas.create_line(x, top, x, bottom, fill=colors["border"], dash=(2, 4))
                price_tick = price_min + (price_max - price_min) * ratio
                canvas.create_text(x, bottom + 15, text=_tick(price_tick, "price"), fill=price_color)
            else:
                if prices:
                    canvas.create_text(left - 8, y, text=_tick(price_tick, "price"), fill=price_color, anchor="e")
                if values:
                    canvas.create_text(right + 8, y, text=_tick(value_tick, metric), fill=metric_color, anchor="w")

        if scatter:
            canvas.create_text((left + right) / 2, bottom + 37, text=price_label, fill=price_color)
        previous_price = previous_metric = None
        previous_account = previous_at = None
        last_order_day = None
        ceiling_labels = []
        last = len(points) - 1
        dates = [p.at.timestamp() for p in points if p.at is not None]
        use_dates = len(dates) == len(points) and max(dates, default=0) > min(dates, default=0)
        low, high = (min(dates), max(dates)) if use_dates else (0, 1)
        last_label = left - 100
        intraday = bool(use_dates and points[0].at.date() == points[-1].at.date())
        for index, point in enumerate(points):
            value = getattr(point, metric)
            price = getattr(point, price_field)
            marker = True
            if scatter:
                x = left + (right - left) * (price - price_min) / (price_max - price_min)
            else:
                ratio = (point.at.timestamp() - low) / (high - low) if use_dates else (index / last if last else .5)
                x = left + (right - left) * ratio
                if index == last or (x - last_label >= 83 and right - x >= 83):
                    label = (point.at.strftime("%H:%M" if intraday else "%d.%m.%Y") if point.at else
                             _short_period(point.period))
                    canvas.create_text(x, bottom + 15, text=label, fill=colors["muted"])
                    last_label = x
                marker = {"ceiling_price": point.seller_marker, "site_price": point.site_marker}.get(price_field, True)
                if previous_account != point.account or (self.order_view and previous_at and point.at
                                                         and (point.at - previous_at).days > 1):
                    previous_price = None
                previous_account, previous_at = point.account, point.at
                if marker:
                    previous_price = self._mark(point, x, price, price_min, price_max,
                                                top, bottom, price_color, previous_price, step=point.monitored)
            if point.demand:
                continuous = (last_order_day and last_order_day.complete and point.demand.complete
                              and (point.demand.day - last_order_day.day).days == 1)
                previous_metric = self._mark(point, x, value, value_min, value_max, top, bottom, metric_color,
                                             previous_metric if continuous else None,
                                             diamond=True, hollow=not point.demand.complete)
                last_order_day = point.demand
            elif point.run_id is not None:
                previous_metric = self._mark(point, x, value, value_min, value_max,
                                             top, bottom, metric_color, previous_metric, diamond=not scatter)
            position = previous_metric if scatter else previous_price if marker else None
            if price_field == "ceiling_price" and price is not None and position is not None and not point.demand:
                ceiling_labels.append((*position, price))
            if scatter:
                previous_metric = None

        self._draw_ceiling_labels(ceiling_labels, top, price_color)

    def _draw_competitor_comparison(self, metric: str, metric_label: str, width: int, height: int) -> None:
        """Draw public own-card and competitor prices per item on one time axis."""
        canvas, colors = self.canvas, self.app.colors
        reports = sorted(
            (point for point in self.points if point.run_id is not None and point.at is not None
             and getattr(point, metric) is not None),
            key=lambda point: point.at,
        )
        price_points = self.competitor_points
        price_values = [
            value for point in price_points
            for value in (point.own_price, point.minimum, point.median) if value is not None
        ]
        metric_values = [getattr(point, metric) for point in reports]
        price_min, price_max = axis_bounds(price_values)
        metric_min, metric_max = axis_bounds(metric_values, include_zero=metric != "profitability")

        left, right, top, bottom = 92, width - 98, 62, height - 56
        canvas.create_text(left, 18, text="Цена за 1 шт., ₽", fill=colors["accent"], anchor="w")
        if metric_values:
            canvas.create_text(right, 18, text=metric_label, fill=colors["positive"], anchor="e")

        legend = (
            ("● Наша карточка", colors["accent"]),
            ("◆ Минимум конкурентов", colors["warning"]),
            ("● Медиана конкурентов", colors["negative"]),
        )
        legend_x = left
        for label, color in legend:
            item = canvas.create_text(legend_x, 40, text=label, fill=color, anchor="w")
            box = canvas.bbox(item)
            legend_x = (box[2] + 18) if box else legend_x + 150

        for index in range(5):
            ratio = index / 4
            y = top + (bottom - top) * ratio
            canvas.create_line(left, y, right, y, fill=colors["border"], dash=(2, 4))
            price_tick = price_max - (price_max - price_min) * ratio
            canvas.create_text(left - 8, y, text=_tick(price_tick, "price"),
                               fill=colors["accent"], anchor="e")
            if metric_values:
                metric_tick = metric_max - (metric_max - metric_min) * ratio
                canvas.create_text(right + 8, y, text=_tick(metric_tick, metric),
                                   fill=colors["positive"], anchor="w")

        stamps = [point.at for point in price_points] + [point.at for point in reports]
        timestamps = [stamp.timestamp() for stamp in stamps]
        low, high = min(timestamps), max(timestamps)
        def x_at(stamp):
            return left + (right - left) * ((stamp.timestamp() - low) / (high - low) if high > low else 0.5)

        series = (
            ("own_price", colors["accent"], False),
            ("minimum", colors["warning"], True),
            ("median", colors["negative"], False),
        )
        for field, color, diamond in series:
            previous = None
            for point in price_points:
                value = getattr(point, field)
                if value is None:
                    previous = None
                    continue
                x = x_at(point.at)
                y = top + (bottom - top) * (price_max - value) / (price_max - price_min)
                if previous is not None:
                    canvas.create_line(*previous, x, y, fill=color, width=2)
                if diamond:
                    canvas.create_polygon(x, y - 5, x + 5, y, x, y + 5, x - 5, y,
                                          fill=color, outline=color)
                else:
                    canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill=color, outline=color)
                self.comparison_markers.append((x, y, point, field))
                previous = (x, y)

        previous_metric = None
        for point in reports:
            x = x_at(point.at)
            previous_metric = self._mark(
                point, x, getattr(point, metric), metric_min, metric_max,
                top, bottom, colors["positive"], previous_metric, diamond=True,
            )

        labels = sorted(set(stamps))
        intraday = bool(labels and all(stamp.date() == labels[0].date() for stamp in labels))
        last_label = left - 100
        for index, stamp in enumerate(labels):
            x = x_at(stamp)
            if index == len(labels) - 1 or x - last_label >= 86:
                label = stamp.strftime("%H:%M" if intraday else "%d.%m.%Y")
                canvas.create_text(x, bottom + 15, text=label, fill=colors["muted"])
                last_label = x

    def _show_tooltip(self, x: float, y: float, text: str) -> None:
        canvas, colors = self.canvas, self.app.colors
        item = canvas.create_text(0, 0, text=text, anchor="nw", fill=colors["text"], tags="tooltip")
        box = canvas.bbox(item)
        if box:
            canvas.coords(item, max(8, min(x + 12, canvas.winfo_width() - (box[2] - box[0]) - 12)),
                          max(8, y - 84))
            x1, y1, x2, y2 = canvas.bbox(item)
            background = canvas.create_rectangle(x1 - 6, y1 - 4, x2 + 6, y2 + 4, tags="tooltip",
                                                 fill=colors["surface_alt"], outline=colors["border"])
            canvas.tag_lower(background, item)

    def _draw_ceiling_labels(self, labels: list[tuple[float, float, float]], top: int, color: str) -> None:
        canvas = self.canvas
        # Give recent reports priority when two price labels would overlap.
        for x, y, price in reversed(labels):
            near_top = y < top + 22
            label = canvas.create_text(
                x, y + 7 if near_top else y - 7, text=_money(price),
                anchor="n" if near_top else "s", fill=color, tags="ceiling_price_label",
            )
            box = canvas.bbox(label)
            if box and any(
                item != label and "ceiling_price_label" in canvas.gettags(item)
                for item in canvas.find_overlapping(*box)
            ):
                canvas.delete(label)

    def _mark(self, point, x, value, minimum, maximum, top, bottom, color, previous, *, diamond=False, step=False, hollow=False):
        if value is None:
            return None
        y = top + (bottom - top) * (maximum - value) / (maximum - minimum)
        if previous is not None:
            if step:
                self.canvas.create_line(*previous, x, previous[1], x, y, fill=color, width=2)
            else:
                self.canvas.create_line(*previous, x, y, fill=color, width=2)
        if diamond:
            self.canvas.create_polygon(x, y - 5, x + 5, y, x, y + 5, x - 5, y,
                                       fill=self.app.colors["surface"] if hollow else color, outline=color, width=2)
        else:
            self.canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill=color, outline=color)
        self.markers.append((x, y, point))
        return x, y

    def _hover(self, event) -> None:
        canvas = self.canvas
        canvas.delete("tooltip")
        if self.price_var.get() == COMPETITOR_COMPARISON_LABEL:
            candidates = [
                (x, y, "price", point, field)
                for x, y, point, field in self.comparison_markers
            ] + [
                (x, y, "metric", point, "")
                for x, y, point in self.markers
            ]
            if not candidates:
                return
            x, y, kind, point, field = min(
                candidates, key=lambda marker: (marker[0] - event.x) ** 2 + (marker[1] - event.y) ** 2,
            )
            if (x - event.x) ** 2 + (y - event.y) ** 2 > 144:
                return
            if kind == "price":
                labels = {
                    "own_price": "Наша карточка",
                    "minimum": "Минимум конкурентов",
                    "median": "Медиана конкурентов",
                }
                def per_item(value):
                    return "—" if value is None else f"{_number(value)} ₽/шт."
                own = per_item(point.own_price)
                minimum = per_item(point.minimum)
                median_price = per_item(point.median)
                text = (
                    f"Проверка Ozon · {point.at.astimezone().strftime('%d.%m.%Y %H:%M:%S')}\n"
                    f"{labels[field]}: {per_item(getattr(point, field))}\n"
                    f"Наша карточка: {own}\n"
                    f"Минимум конкурентов: {minimum}\n"
                    f"Медиана конкурентов: {median_price}\n"
                    f"Подтверждено карточек конкурентов: {point.competitor_count}"
                )
            else:
                value = getattr(point, CHART_METRICS[self.metric_var.get()])
                formatted = "—" if value is None else _number(value) if self.metric_var.get() in (
                    ORDER_LABEL, "Объём продаж, шт.",
                ) else _optional_money(value) if self.metric_var.get() == "Чистая прибыль, ₽" else _optional_percent(value)
                text = f"Отчёт №{self.app._run_number(point.run_id)} · {point.period}\n{self.metric_var.get()}: {formatted}"
            self._show_tooltip(x, y, text)
            return
        if not self.markers:
            return
        x, y, point = min(self.markers, key=lambda marker: (marker[0] - event.x) ** 2 + (marker[1] - event.y) ** 2)
        if (x - event.x) ** 2 + (y - event.y) ** 2 > 144:
            return
        label = self.metric_var.get()
        metric = CHART_METRICS[label]
        value = getattr(point, metric)
        formatted = "—" if value is None else _number(value) if metric in ("units", "ordered") else (
            _optional_money(value) if metric == "net_profit" else _optional_percent(value)
        )
        price_label = self.price_var.get()
        price = getattr(point, PRICE_TYPES[price_label])
        price_text = _optional_money(price)
        title = ("День заказа" if point.demand else f"Отчёт №{self.app._run_number(point.run_id)}"
                 if point.run_id is not None else "Цена Ozon")
        text = f"{title} · {point.period}\n{price_label.split(',')[0]}: {price_text}"
        stamp = point.site_checked if self.price_var.get() == SITE_PRICE_LABEL else point.seller_checked
        if price_label != PRICE_LABEL and stamp:
            text += f" · проверено {stamp}"
        if point.demand:
            text += f"\n{ORDER_LABEL}: {formatted} · {point.demand.coverage}"
        elif point.run_id is not None:
            text += f"\n{label} за период: {formatted}"
        self._show_tooltip(x, y, text)


def _tick(value: float, metric: str) -> str:
    if metric == "profitability":
        return f"{value:.1%}"
    decimals = 2 if metric == "price" else 0
    return f"{value:,.{decimals}f}".replace(",", " ")


class ProductSelectionDialog(tk.Toplevel):
    def __init__(self, app, products: dict[str, str], articles: set[str]):
        super().__init__(app)
        self.title("Товары для анализа цены")
        self.transient(app)
        self.geometry("700x460")
        self.minsize(480, 300)
        self.grab_set()
        self.configure(background=app.colors["window"])
        self.result: set[str] | None = None
        self.selected = articles.intersection(products)
        self.products = products
        self.visible_articles: list[str] = []

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.query = tk.StringVar(master=self)
        search = ttk.Entry(self, textvariable=self.query)
        search.grid(row=0, column=0, sticky="ew", padx=(14, 6), pady=(14, 6))
        ttk.Label(self, text="Поиск по артикулу или названию").grid(row=0, column=1, sticky="w", padx=(0, 14))
        listing = ttk.Frame(self)
        listing.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=14, pady=6)
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(0, weight=1)
        self.listbox = tk.Listbox(
            listing, selectmode=tk.MULTIPLE, exportselection=False,
            background=app.colors["surface"], foreground=app.colors["text"],
            selectbackground=app.colors["selection"], selectforeground=app.colors["text"],
        )
        self.listbox.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(listing, orient="vertical", command=self.listbox.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.listbox.configure(yscrollcommand=scroll.set)

        actions = ttk.Frame(self)
        actions.grid(row=2, column=0, columnspan=2, sticky="ew", padx=14, pady=(4, 12))
        actions.columnconfigure(2, weight=1)
        self.count = tk.StringVar(master=self)
        ttk.Button(actions, text="Выбрать все", command=self._select_all).grid(row=0, column=0, padx=(0, 6))
        ttk.Button(actions, text="Снять все", command=self._clear).grid(row=0, column=1)
        ttk.Label(actions, textvariable=self.count).grid(row=0, column=2, sticky="w", padx=8)
        ttk.Button(actions, text="Отмена", command=self.destroy).grid(row=0, column=3, padx=6)
        ttk.Button(actions, text="Применить", style="Accent.TButton", command=self._confirm).grid(row=0, column=4)
        self.listbox.bind("<<ListboxSelect>>", lambda _event: self._read_selection())
        self.query.trace_add("write", lambda *_args: self._refill())
        self.bind("<Escape>", lambda _event: self.destroy())
        self._refill()
        search.focus_set()

    def _read_selection(self) -> None:
        self.selected.difference_update(self.visible_articles)
        self.selected.update(self.visible_articles[index] for index in self.listbox.curselection())
        self.count.set(f"Выбрано: {len(self.selected)}")

    def _refill(self) -> None:
        query = self.query.get().strip().casefold()
        self.visible_articles = []
        self.listbox.delete(0, tk.END)
        for article, name in self.products.items():
            label = f"{article}  ·  {name}"
            if query in label.casefold():
                self.visible_articles.append(article)
                self.listbox.insert(tk.END, label)
                if article in self.selected:
                    self.listbox.selection_set(tk.END)
        self.count.set(f"Выбрано: {len(self.selected)}")

    def _select_all(self) -> None:
        self.selected.update(self.products)
        self._refill()

    def _clear(self) -> None:
        self.selected.clear()
        self._refill()

    def _confirm(self) -> None:
        self._read_selection()
        self.result = self.selected
        self.destroy()

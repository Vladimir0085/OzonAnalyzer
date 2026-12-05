from __future__ import annotations

import tkinter as tk
from datetime import date
from tkinter import filedialog, messagebox, ttk

from .models import RunSummary
from .price_analysis import (
    CEILING_PRICE_LABEL,
    METRICS,
    PRICE_LABEL,
    PriceAnalysisPoint,
    axis_bounds,
    build_price_analysis_points,
)
from .price_analysis_export import export_price_analysis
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


PRICE_TYPES = {PRICE_LABEL: "price", CEILING_PRICE_LABEL: "ceiling_price"}


class PriceAnalysisTab(ttk.Frame):
    def __init__(self, app):
        super().__init__(app.notebook, padding=4)
        self.app = app
        self.runs: list[RunSummary] = []
        self.articles: set[str] = set()
        self.points: list[PriceAnalysisPoint] = []
        self.markers: list[tuple[float, float, PriceAnalysisPoint]] = []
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
        price_combo = ttk.Combobox(
            price_kind, textvariable=self.price_var, state="readonly", values=tuple(PRICE_TYPES), width=23,
        )
        price_combo.grid(row=0, column=1, padx=(0, 12))
        price_combo.bind("<<ComboboxSelected>>", lambda _event: self.draw())
        metric = toolbar.add_group()
        ttk.Label(metric, text="Сравнить с:").grid(row=0, column=0, padx=(0, 6))
        self.metric_var = tk.StringVar(master=self, value=next(iter(METRICS)))
        self.metric_combo = ttk.Combobox(
            metric, textvariable=self.metric_var, state="readonly", width=24, values=tuple(METRICS),
        )
        self.metric_combo.grid(row=0, column=1, padx=(0, 12))
        self.metric_combo.bind("<<ComboboxSelected>>", lambda _event: self.draw())
        view = toolbar.add_group()
        self.view_var = tk.StringVar(master=self, value="time")
        for column, (value, title) in enumerate((("time", "По периодам"), ("scatter", "Связь с ценой"))):
            ttk.Radiobutton(view, text=title, value=value, variable=self.view_var, command=self.draw).grid(
                row=0, column=column, padx=(0, 6),
            )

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
        self.order_window = None
        self.canvas = tk.Canvas(self, height=270, highlightthickness=1, bd=0)
        self.canvas.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        self.canvas.bind("<Configure>", lambda _event: self.draw())
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", lambda _event: self.canvas.delete("tooltip"))

        self.tree = app._create_tree(
            self, ["run", "period", "price", "ceiling_price", "units", "net_profit", "profitability"],
            ["№ отчёта", "Период", PRICE_LABEL, CEILING_PRICE_LABEL, *METRICS], row=3,
            widths=[80, 180, 195, 175, 135, 140, 120], height=6,
        )

    def open_order_analysis(self) -> None:
        from .order_analysis_ui import OrderAnalysisWindow

        if self.order_window is None or not self.order_window.winfo_exists():
            article = next(iter(self.articles)) if len(self.articles) == 1 else ""
            self.order_window = OrderAnalysisWindow(self.app, article)
        else:
            self.order_window.lift()
            self.order_window.load()

    def open_ceiling_price_history(self) -> None:
        article = next(iter(self.articles)) if len(self.articles) == 1 else ""
        selection = self.tree.selection()
        self.app.open_ceiling_price_history(article, int(selection[0]) if selection else None)

    def set_runs(self, runs: list[RunSummary]) -> None:
        self.runs = [run for run in runs if not getattr(run, "incomplete", False)]
        self.history_dirty = True
        self.products_button.configure(state="normal" if self.runs else "disabled")
        self.on_tab_changed()

    def on_tab_changed(self, _event=None) -> None:
        if self.app.notebook.select() == str(self):
            if self.history_dirty:
                self.refresh()
            else:
                self.draw()

    def choose_products(self) -> None:
        products = self.app.db.historical_products(exclude_archived=True)
        if not products:
            return
        dialog = ProductSelectionDialog(self.app, products, self.articles)
        self.wait_window(dialog)
        if dialog.result is not None:
            self.articles = dialog.result
            self.refresh()

    def export(self) -> None:
        available = self.app.db.historical_products(exclude_archived=True)
        products = {article: name for article, name in available.items() if article in self.articles}
        runs = _filter_runs_by_years(self.runs, self._selected_years())
        if not products or not runs:
            return
        destination = filedialog.asksaveasfilename(
            title="Выгрузить анализ цен",
            initialdir=str(self.app.service.paths["exports"]),
            initialfile="Анализ_цен_Ozon.xlsx",
            defaultextension=".xlsx",
            filetypes=[("Книга Excel", "*.xlsx")],
            parent=self,
        )
        if not destination:
            return
        try:
            path = export_price_analysis(
                destination, runs, products, self.app.db.load_calculation, self.app.run_number_by_id,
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
            years = sorted({year for run in self.runs for year in _run_years(run)})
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
            self.articles.intersection_update(self.app.db.historical_products(exclude_archived=True))
        label = "Выбрать товары…"
        if len(self.articles) == 1:
            label = f"Товар: {next(iter(self.articles))}"
        elif self.articles:
            label = f"Выбрано товаров: {len(self.articles)}"
        self.products_text.set(label)
        self.export_button.configure(state="normal" if self.articles and runs else "disabled")
        self.points = build_price_analysis_points(runs, self.articles, self.app.db.load_calculation)
        self.history_dirty = False
        self.tree.delete(*self.tree.get_children())
        for point in self.points:
            self.tree.insert("", "end", iid=str(point.run_id), values=(
                self.app._run_number(point.run_id), point.period, _optional_money(point.price),
                _optional_money(point.ceiling_price),
                _number(point.units), _money(point.net_profit),
                _optional_percent(point.profitability),
            ))
        self.draw()

    def draw(self) -> None:
        price_label = self.price_var.get()
        price_field = PRICE_TYPES[price_label]
        if price_field == "price":
            note = "Средняя цена учитывает выручку с баллами и возвраты."
        elif len(self.articles) > 1:
            note = "Цены товаров взвешены по объёму продаж."
        else:
            note = "Предельная цена берётся из начислений или из истории ручных цен."
        self.chart_note.set(note)
        canvas = self.canvas
        colors = self.app.colors
        canvas.delete("all")
        canvas.configure(background=colors["surface"], highlightbackground=colors["border"])
        self.markers.clear()
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 280 or height < 140:
            return

        metric_label = self.metric_var.get()
        metric = METRICS[metric_label]
        scatter = self.view_var.get() == "scatter"
        points = self.points if not scatter else [
            point for point in self.points if getattr(point, price_field) is not None and getattr(point, metric) is not None
        ]
        if not points:
            message = "Нет отчётов для выбранных товаров и периода"
            if not self.runs:
                message = "Импортируйте отчёты, чтобы начать анализ"
            elif not self.articles:
                message = "Выберите один или несколько товаров"
            elif scatter and self.points:
                message = "За выбранный период нет точек с ценой и выбранным показателем"
            canvas.create_text(width / 2, height / 2, text=message, fill=colors["muted"], width=width - 32)
            return

        left, right, top, bottom = 92, width - (32 if scatter else 98), 43, height - 56
        prices = [getattr(point, price_field) for point in points if getattr(point, price_field) is not None]
        values = [getattr(point, metric) for point in points if getattr(point, metric) is not None]
        price_min, price_max = axis_bounds(prices)
        value_min, value_max = axis_bounds(values, include_zero=metric != "profitability")
        price_color, metric_color = colors["accent"], colors["positive"]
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
        ceiling_labels = []
        last = len(points) - 1
        label_intervals = min(last, 7)
        labels_at = {round(i * last / label_intervals) for i in range(label_intervals + 1)} if last else {0}
        for index, point in enumerate(points):
            value = getattr(point, metric)
            price = getattr(point, price_field)
            if scatter:
                x = left + (right - left) * (price - price_min) / (price_max - price_min)
            else:
                x = left + (right - left) * (index / last if last else 0.5)
                if index in labels_at:
                    canvas.create_text(x, bottom + 15, text=_short_period(point.period), fill=colors["muted"])
                previous_price = self._mark(point, x, price, price_min, price_max,
                                            top, bottom, price_color, previous_price)
            previous_metric = self._mark(point, x, value, value_min, value_max,
                                         top, bottom, metric_color, previous_metric, diamond=not scatter)
            position = previous_metric if scatter else previous_price
            if price_field == "ceiling_price" and position is not None:
                ceiling_labels.append((*position, price))
            if scatter:
                previous_metric = None

        self._draw_ceiling_labels(ceiling_labels, top, price_color)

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

    def _mark(self, point, x, value, minimum, maximum, top, bottom, color, previous, *, diamond=False):
        if value is None:
            return None
        y = top + (bottom - top) * (maximum - value) / (maximum - minimum)
        if previous is not None:
            self.canvas.create_line(*previous, x, y, fill=color, width=2)
        if diamond:
            self.canvas.create_polygon(x, y - 5, x + 5, y, x, y + 5, x - 5, y, fill=color)
        else:
            self.canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill=color, outline=color)
        self.markers.append((x, y, point))
        return x, y

    def _hover(self, event) -> None:
        canvas = self.canvas
        canvas.delete("tooltip")
        if not self.markers:
            return
        x, y, point = min(self.markers, key=lambda marker: (marker[0] - event.x) ** 2 + (marker[1] - event.y) ** 2)
        if (x - event.x) ** 2 + (y - event.y) ** 2 > 144:
            return
        label = self.metric_var.get()
        metric = METRICS[label]
        value = getattr(point, metric)
        formatted = _number(value) if metric == "units" else (
            _optional_money(value) if metric == "net_profit" else _optional_percent(value)
        )
        price_label = self.price_var.get()
        price = getattr(point, PRICE_TYPES[price_label])
        price_text = _optional_money(price)
        text = (f"Отчёт №{self.app._run_number(point.run_id)} · {point.period}\n"
                f"{price_label.split(',')[0]}: {price_text}\n{label}: {formatted}")
        colors = self.app.colors
        item = canvas.create_text(0, 0, text=text, anchor="nw", fill=colors["text"], tags="tooltip")
        box = canvas.bbox(item)
        if box:
            canvas.coords(item, max(8, min(x + 12, canvas.winfo_width() - (box[2] - box[0]) - 12)), max(8, y - 72))
            x1, y1, x2, y2 = canvas.bbox(item)
            background = canvas.create_rectangle(x1 - 6, y1 - 4, x2 + 6, y2 + 4, tags="tooltip",
                                                 fill=colors["surface_alt"], outline=colors["border"])
            canvas.tag_lower(background, item)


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

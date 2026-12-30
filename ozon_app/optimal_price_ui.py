"""Вкладка «Оптимальная цена»: сценарий прибыли при заданной эластичности."""
from __future__ import annotations

import json
import tkinter as tk
from collections import Counter
from tkinter import messagebox, ttk

from .optimal_price import (
    DEFAULT_DEMAND_ADJUSTMENT_PERCENT,
    DEFAULT_ELASTICITY,
    DEFAULT_PRICE_BAND_PERCENT,
    DEFAULT_UNCERTAINTY,
    OptimizerAssumptions,
    ProductOptimization,
    demand_average,
    ladder_problems,
    optimize_product,
)


SETTINGS_KEY = "optimal_price_assumptions_v1"
COLUMNS_KEY = "optimal_price_columns_v1"
OPTIMAL_COLUMN_SPECS = (
    ("article", "Артикул", 92), ("name", "Товар", 185),
    ("base_seller", "Текущая цена продавца", 95), ("base_avg", "Текущая средняя цена", 95),
    ("q0", "Заказы/день", 82), ("cost", "Себестоимость ед.", 90),
    ("base_profit", "Прибыль/день сейчас", 105), ("e", "e", 48),
    ("opt_seller", "Оптимум продавца", 95), ("opt_avg", "Ожидаемая средняя", 95),
    ("opt_units", "Ожид. заказы/день", 90), ("opt_profit", "Ожид. прибыль/день", 105),
    ("planned_profitability", "Планируемая доходность (ПД)", 115),
    ("delta", "Δ прибыли/день", 95), ("band", "Диапазон оптимума", 140),
    ("ladder_now", "Лестница сейчас", 155), ("ladder_optimum", "Лестница при оптимуме", 235),
    ("status", "Статус сценария", 270),
)


def _num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")


def _rub(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else _num(value, digits) + " ₽"


def _selected_points(out: ProductOptimization, maximum: int = 25):
    """Проредить кривую для показа, сохранив текущую цену, оптимум и границы."""
    curve = list(out.curve)
    if len(curve) <= maximum:
        return curve
    wanted = {0, len(curve) - 1}
    if out.optimum_seller_price is not None:
        wanted.add(min(range(len(curve)), key=lambda i: abs(curve[i].seller_price - out.optimum_seller_price)))
    if out.base_seller_price is not None:
        wanted.add(min(range(len(curve)), key=lambda i: abs(curve[i].seller_price - out.base_seller_price)))
    step = max(1, (len(curve) - 1) // (maximum - 1))
    wanted.update(range(0, len(curve), step))
    return [curve[i] for i in sorted(wanted)]


class OptimalPriceTab(ttk.Frame):
    def __init__(self, app, monitor=None) -> None:
        super().__init__(app.cost_catalog_tabs, padding=6)
        self.app = app
        self.rows: dict[str, ProductOptimization] = {}
        self._loading = False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)

        ttk.Label(self, text="Оптимальная цена — сценарный расчёт", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", pady=(4, 2),
        )
        ttk.Label(
            self, style="Muted.TLabel", wraplength=1120, justify="left",
            text=(
                "Это не прогноз и не команда Ozon: цена в Ozon не меняется. "
                "Вы задаёте эластичность спроса — на сколько процентов меняются заказы при изменении "
                "фактической средней цены на 1%. Модель считает Q = Q₀ × (P/P₀)^(−e), сохраняя "
                "наблюдаемый коэффициент скидки Ozon, ставки комиссии/баллов/налога и удельные затраты "
                "выбранного отчёта. Цены Ozon — целые рубли в поисковом диапазоне; текущая цена входит "
                "в сравнение. Заказы Q₀ — среднее за последние полные закрытые дни в окне 28 дней.",
            ),
        ).grid(row=1, column=0, sticky="w", pady=(0, 5))

        controls = ttk.Frame(self)
        controls.grid(row=2, column=0, sticky="w", pady=(0, 4))
        saved = self._load_assumptions()
        self.elasticity_var = tk.StringVar(master=self, value=_num(saved.elasticity, 2))
        self.uncertainty_var = tk.StringVar(master=self, value=_num(saved.uncertainty, 2))
        self.demand_adjustment_var = tk.StringVar(master=self, value=_num(saved.demand_adjustment_percent, 1))
        self.band_var = tk.StringVar(master=self, value=_num(saved.price_band_percent, 0))
        for label, variable, width in (
            ("Эластичность e:", self.elasticity_var, 7),
            ("Неопределённость ±:", self.uncertainty_var, 6),
            ("Поправка спроса, %:", self.demand_adjustment_var, 7),
            ("Диапазон цены ±%:", self.band_var, 6),
        ):
            ttk.Label(controls, text=label).pack(side="left", padx=(0, 3))
            ttk.Entry(controls, textvariable=variable, width=width).pack(side="left", padx=(0, 10))
        ttk.Button(controls, text="Рассчитать", style="Accent.TButton", command=self.apply_inputs).pack(side="left", padx=(0, 6))
        ttk.Button(controls, text="Сбросить допущения", command=self.reset_inputs).pack(side="left", padx=(0, 6))
        ttk.Button(controls, text="Настроить столбцы…", command=self.open_column_settings).pack(side="left")

        self.summary_var = tk.StringVar(master=self)
        ttk.Label(self, textvariable=self.summary_var, style="Muted.TLabel", wraplength=1120, justify="left").grid(
            row=3, column=0, sticky="w", pady=(0, 4),
        )
        self.detail_note_var = tk.StringVar(master=self, value="Выберите товар в таблице, чтобы увидеть кривую прибыли и допущения.")
        ttk.Label(self, textvariable=self.detail_note_var, wraplength=1120, justify="left").grid(
            row=4, column=0, sticky="w", pady=(0, 4),
        )

        table = ttk.Frame(self)
        table.grid(row=5, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        from .overview_column_settings import normalize_column_preferences, visible_column_ids
        self.columns = OPTIMAL_COLUMN_SPECS
        self.column_preferences = normalize_column_preferences(
            self.app.db.get_setting(COLUMNS_KEY, ""), OPTIMAL_COLUMN_SPECS,
        )
        self.tree = ttk.Treeview(table, columns=[key for key, _title, _width in self.columns], show="headings",
                                 selectmode="browse", height=11)
        for key, title, width in self.columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=44, stretch=False, anchor="w" if key in {"article", "name", "status"} else "e")
        ybar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        xbar = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        self.tree.tag_configure("boundary", foreground="#d6a100")
        self.tree.tag_configure("insufficient", foreground="#888888")
        self.tree.tag_configure("violation", background="#5a1f1f")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self._apply_column_preferences()

        ttk.Label(self, text="Кривая прибыли выбранного товара (при базовой эластичности):", style="Section.TLabel").grid(
            row=6, column=0, sticky="w", pady=(6, 2),
        )
        detail = ttk.Frame(self)
        detail.grid(row=7, column=0, sticky="ew")
        detail.columnconfigure(0, weight=1)
        dcols = (
            ("seller", "Цена продавца", 100), ("average", "Ожидаемая средняя", 105),
            ("units", "Заказы/день", 90), ("revenue", "Выручка/день", 105),
            ("unit_profit", "Чистая прибыль/ед.", 110), ("profit", "Чистая прибыль/день", 115),
            ("margin", "Доходность", 90),
        )
        self.detail_tree = ttk.Treeview(detail, columns=[c[0] for c in dcols], show="headings", height=4, selectmode="browse")
        for key, title, width in dcols:
            self.detail_tree.heading(key, text=title)
            self.detail_tree.column(key, width=width, minwidth=50, stretch=False, anchor="e")
        self.detail_tree.grid(row=0, column=0, sticky="ew")
        self.detail_tree.tag_configure("current", foreground="#3b8eea")
        self.detail_tree.tag_configure("optimum", background="#204a35")

        self.refresh()

    def _load_assumptions(self) -> OptimizerAssumptions:
        try:
            data = json.loads(self.app.db.get_setting(SETTINGS_KEY, "{}"))
            return OptimizerAssumptions(
                elasticity=float(data.get("elasticity", DEFAULT_ELASTICITY)),
                uncertainty=float(data.get("uncertainty", DEFAULT_UNCERTAINTY)),
                demand_adjustment_percent=float(data.get("demand_adjustment_percent", DEFAULT_DEMAND_ADJUSTMENT_PERCENT)),
                price_band_percent=float(data.get("price_band_percent", DEFAULT_PRICE_BAND_PERCENT)),
            ).validated()
        except (ValueError, TypeError, AttributeError):
            return OptimizerAssumptions()

    def _read_inputs(self) -> OptimizerAssumptions:
        def number(variable, label):
            raw = variable.get().replace(",", ".").strip()
            try:
                return float(raw)
            except ValueError:
                raise ValueError(f"Введите число: {label}.") from None
        return OptimizerAssumptions(
            elasticity=number(self.elasticity_var, "эластичность"),
            uncertainty=number(self.uncertainty_var, "неопределённость"),
            demand_adjustment_percent=number(self.demand_adjustment_var, "поправка спроса"),
            price_band_percent=number(self.band_var, "диапазон цены"),
        ).validated()

    def apply_inputs(self) -> None:
        try:
            assumptions = self._read_inputs()
        except ValueError as exc:
            messagebox.showwarning("Оптимальная цена", str(exc), parent=self)
            return
        self.app.db.set_setting(SETTINGS_KEY, json.dumps({
            "version": 1, "elasticity": assumptions.elasticity, "uncertainty": assumptions.uncertainty,
            "demand_adjustment_percent": assumptions.demand_adjustment_percent,
            "price_band_percent": assumptions.price_band_percent,
        }, ensure_ascii=False))
        self.refresh(assumptions)

    def reset_inputs(self) -> None:
        defaults = OptimizerAssumptions()
        self.elasticity_var.set(_num(defaults.elasticity, 2))
        self.uncertainty_var.set(_num(defaults.uncertainty, 2))
        self.demand_adjustment_var.set(_num(defaults.demand_adjustment_percent, 1))
        self.band_var.set(_num(defaults.price_band_percent, 0))
        self.apply_inputs()

    def _apply_column_preferences(self) -> None:
        from .overview_column_settings import visible_column_ids
        self.tree.configure(displaycolumns=visible_column_ids(self.column_preferences))

    def open_column_settings(self) -> None:
        from .overview_column_settings import (
            OverviewColumnDialog, normalize_column_preferences, serialize_column_preferences,
        )
        headings = {key: title for key, title, _width in OPTIMAL_COLUMN_SPECS}
        dialog = OverviewColumnDialog(
            self.winfo_toplevel(), self.column_preferences, headings,
            column_specs=OPTIMAL_COLUMN_SPECS, section_title="Оптимальная цена",
        )
        self.wait_window(dialog)
        if not dialog.confirmed:
            return
        try:
            payload = serialize_column_preferences(dialog.preferences, OPTIMAL_COLUMN_SPECS)
            self.app.db.set_setting(COLUMNS_KEY, payload)
        except Exception as exc:
            messagebox.showerror("Настройка столбцов", str(exc), parent=self)
            return
        self.column_preferences = normalize_column_preferences(payload, OPTIMAL_COLUMN_SPECS)
        self._apply_column_preferences()

    def _status_text(self, out: ProductOptimization) -> str:
        if out.status == "insufficient_history":
            return f"Нужно ≥14 полных дней, есть {out.demand_days}"
        if out.status == "missing_price":
            return "Нет текущей цены Ozon API"
        if out.status == "no_sales":
            return "Нет продаж в выбранном отчёте"
        if out.status == "missing_cost":
            return "Не заполнена себестоимость"
        if out.status == "missing_period_price":
            return "Нет цены периода для пересчёта"
        if out.status == "no_demand":
            return "Нет спроса по заказам"
        if out.status == "no_finite_optimum":
            return "e≤1: граница диапазона, нет внутреннего оптимума"
        if out.status == "upper_boundary":
            return "Оптимум на верхней границе диапазона"
        if out.status == "lower_boundary":
            return "Оптимум на нижней границе диапазона"
        if out.delta_daily_profit is not None and out.delta_daily_profit <= 0.02:
            return "Оставить текущую цену"
        return "Внутренний максимум при допущениях"

    def refresh(self, assumptions: OptimizerAssumptions | None = None, *, select_article: str | None = None) -> None:
        if self._loading:
            return
        self._loading = True
        try:
            assumptions = assumptions or self._read_inputs()
            previous = select_article or next(iter(self.tree.selection()), None)
            self.tree.delete(*self.tree.get_children())
            self.detail_tree.delete(*self.detail_tree.get_children())
            self.rows = {}
            calculation = self.app._active_report_calculation()
            if calculation is None:
                self.summary_var.set("Нет выбранного расчёта: загрузите отчёт Ozon.")
                self.detail_note_var.set("")
                return
            from .order_demand import OrderDemand
            from .overview_current import current_ceiling_prices
            from .seller_reports import ozon_today
            monitor = getattr(self.app, "price_monitor", None)
            account = getattr(monitor, "account_id", None)
            prices = current_ceiling_prices(self.app.db, account)
            orders = OrderDemand.read(self.app.db, account)
            today = ozon_today()
            ladder = {row.article: row for row in getattr(getattr(self.app, "price_ladder_tab", None), "all_rows", [])}
            from .price_ladder import volume_of
            pending = {}
            categories = {}
            for result in calculation.products:
                average, days = demand_average(orders, result.article, today)
                ladder_row = ladder.get(result.article)
                out = optimize_product(
                    result, calculation.tax_rate, prices.get(result.article), average, days, assumptions,
                    competitor_min=getattr(ladder_row, "competitor_min", None),
                    wb_min=getattr(ladder_row, "wb_min", None),
                )
                self.rows[result.article] = out
                category = result.category or "Без категории"
                categories[result.article] = (category, volume_of(result.name, result.article))
                status = self._status_text(out)
                if out.sufficient:
                    if out.optimum_seller_price == out.base_seller_price and out.delta_daily_profit <= 0.02:
                        status = "Оставить текущую цену"
                    if out.status in {"upper_boundary", "lower_boundary", "no_finite_optimum"}:
                        tags = ("boundary",)
                    else:
                        tags = ()
                    band = f"{_num(out.low_optimum_seller_price, 0)}–{_num(out.high_optimum_seller_price, 0)} ₽"
                    prefix = (
                        result.article, result.name, _rub(out.base_seller_price), _rub(out.base_average_price),
                        _num(out.observed_daily_units, 2), _rub(out.unit_cost),
                        _rub(out.base_daily_profit), _num(assumptions.elasticity, 2),
                        _rub(out.optimum_seller_price, 0), _rub(out.optimum_average_price),
                        _num(out.optimum_daily_units, 2), _rub(out.optimum_daily_profit),
                        "—" if out.optimum_profitability is None else _num(out.optimum_profitability * 100, 1) + "%",
                        ("+" if (out.delta_daily_profit or 0) >= 0 else "") + _rub(out.delta_daily_profit), band,
                    )
                else:
                    tags = ("insufficient",)
                    prefix = (result.article, result.name, _rub(out.base_seller_price), _rub(out.base_average_price),
                              _num(out.observed_daily_units, 2), _rub(out.unit_cost), _rub(out.base_daily_profit),
                              _num(assumptions.elasticity, 2), "—", "—", "—", "—", "—", "—", "—")
                pending[result.article] = [result, out, tags, status, prefix]

            # Проверяем оба набора цен одной и той же лестницей: текущие цены
            # продавца и рекомендованные сценарием. Это диагностика, а не
            # скрытое ограничение независимого перебора цен.
            current_entries = [(a, *categories[a], item.base_seller_price) for a, item in self.rows.items()]
            optimum_entries = [(a, *categories[a], item.optimum_seller_price if item.sufficient else None)
                               for a, item in self.rows.items()]
            current_problems = ladder_problems(current_entries)
            optimum_problems = ladder_problems(optimum_entries)
            current_counts = Counter(category for _a, category, _v, price in current_entries if price is not None)
            optimum_counts = Counter(category for _a, category, _v, price in optimum_entries if price is not None)

            def ladder_label(article: str, problems: dict[str, str], available: bool, counts: Counter) -> str:
                if not available:
                    return "—"
                problem = problems.get(article)
                if problem:
                    return "Нарушена: " + problem
                if counts[categories[article][0]] > 1:
                    return "Соблюдается"
                return "Нет пары в категории"

            for article, (result, out, tags, status, prefix) in pending.items():
                now_label = ladder_label(article, current_problems, out.base_seller_price is not None, current_counts)
                optimum_label = ladder_label(article, optimum_problems, out.sufficient, optimum_counts)
                if out.sufficient and article in optimum_problems:
                    tags = (*tags, "violation")
                    status += "; рекомендованная цена нарушает лестницу"
                values = (*prefix, now_label, optimum_label, status)
                self.tree.insert("", "end", iid=result.article, values=values, tags=tags)
            ready = sum(row.sufficient for row in self.rows.values())
            delta = sum(row.delta_daily_profit or 0 for row in self.rows.values() if row.sufficient)
            self.summary_var.set(
                f"Расчёт при e={_num(assumptions.elasticity, 2)} ±{_num(assumptions.uncertainty, 2)}, "
                f"поправка спроса {_num(assumptions.demand_adjustment_percent, 1)}%, диапазон цен ±{_num(assumptions.price_band_percent, 0)}%. "
                f"Числовой сценарий: {ready} из {len(self.rows)} товаров; суммарный ориентир Δ прибыли {_rub(delta)}/день. "
                "Это не факт и не причинная оценка: проверяйте допущения и реакцию рынка."
            )
            if self.rows and previous in self.rows and self.rows[previous].sufficient:
                self.tree.selection_set(previous)
            elif any(item.sufficient for item in self.rows.values()):
                self.tree.selection_set(next(key for key, item in self.rows.items() if item.sufficient))
            elif self.rows:
                first = next(iter(self.rows))
                self.tree.selection_set(first)
            self._render_detail()
        finally:
            self._loading = False

    def _on_select(self, _event=None) -> None:
        if not self._loading:
            self._render_detail()

    def _render_detail(self) -> None:
        selected = next(iter(self.tree.selection()), None)
        out = self.rows.get(selected)
        self.detail_tree.delete(*self.detail_tree.get_children())
        if out is None:
            return
        if not out.sufficient:
            self.detail_note_var.set(f"{out.article}: {out.reason}")
            return
        self.detail_note_var.set(
            f"{out.article} · {out.name}: {self._status_text(out)}. {out.reason} "
            f"База Q₀={_num(out.observed_daily_units, 2)} заказов/день по {out.demand_days} полным дням. "
            f"Текущая цена продавца {_rub(out.base_seller_price, 0)} → ожидаемая средняя {_rub(out.base_average_price)}."
        )
        for point in _selected_points(out):
            tags = ()
            if point.seller_price == out.base_seller_price:
                tags = ("current",)
            elif point.seller_price == out.optimum_seller_price:
                tags = ("optimum",)
            self.detail_tree.insert("", "end", values=(
                _rub(point.seller_price, 0), _rub(point.average_price), _num(point.daily_units, 2),
                _rub(point.daily_revenue), _rub(point.net_profit_per_unit), _rub(point.daily_profit),
                "—" if point.profitability is None else _num(point.profitability * 100, 1) + "%",
            ), tags=tags)

from __future__ import annotations

from datetime import datetime
import json
import time
import tkinter as tk
from tkinter import messagebox, ttk

from .price_ladder import (
    OVERRIDES_SETTING, build_ladder, clear_overrides, clear_uploaded_overrides,
    load_overrides, save_override,
)

LADDER_COLUMNS_SETTING = "price_ladder_columns_v1"
UPLOADED_SETTING = "price_ladder_uploaded_v1"
LADDER_COLUMN_SPECS = (
    ("category", "Кат.", 70), ("volume", "V", 45), ("pack_qty", "уп.шт.", 65), ("article", "Арт.", 62),
    ("name", "Товар", 135), ("ceiling", "ПЦ", 62), ("site_price", "ЦС", 62), ("site_source_note", "Источник ЦС", 230),
    ("competitor_min", "Ozon, ₽/шт.", 92),
    ("competitor_name", "KZN", 62), ("competitor_url", "CZN", 62),
    ("wb_min", "WB, ₽/шт.", 75), ("wb_name", "KWB", 62), ("wb_url", "CWB", 62),
    ("edited", "НПЦ", 62), ("expected_site_price", "ОЦС", 62), ("dumping_price", "ДМП", 62), ("dumping_note", "Пояснение ДМП", 360),
    ("current_average_price", "Текущая средняя цена", 165), ("current_profitability", "ТД", 62),
    ("planned_profitability", "ПД", 62), ("status", "Проверка лестницы", 155),
)
LADDER_CURRENT_AVERAGE_COLUMN = "current_average_price"
LADDER_COMPETITOR_COLUMNS = ("competitor_name", "competitor_url", "wb_min", "wb_name", "wb_url")
LADDER_PROFITABILITY_COLUMNS = ("current_profitability", "planned_profitability")
LADDER_EXPECTED_SITE_COLUMN = "expected_site_price"
LADDER_DUMPING_COLUMN = "dumping_price"
LADDER_DUMPING_NOTE_COLUMN = "dumping_note"
LADDER_HEADING_TOOLTIPS = {
    "category": "Категория товара из справочника. Лестница проверяется отдельно внутри каждой категории.",
    "volume": "V — объём товара в литрах из названия. С увеличением объёма предельная цена должна строго расти.",
    "pack_qty": "уп.шт. — количество штук в упаковке конкурента Ozon, чья минимальная цена показана в столбце «Ozon, ₽/шт.». Это упаковка конкурента, а не нашего товара.",
    "article": "Наш артикул. Двойной щелчок открывает нашу карточку Ozon в Google Chrome.",
    "name": "Название нашего товара из справочника активных товаров.",
    "ceiling": "Пр. цена — наша актуальная предельная цена продавца на Ozon, полученная через Ozon Seller API. Это не цена конкурента.",
    "site_price": "Цена сайта — наша публичная цена карточки на Ozon с банками, подтверждённая товарным отчётом Ozon или проверкой карточки в Chrome. Если после проверки изменилась предельная цена, старая ЦС скрывается до нового подтверждения.",
    "site_source_note": "Источник и время последнего подтверждения цены сайта: «Ozon API» — товарный отчёт Ozon; «Chrome ДД.ММ ЧЧ:ММ» — фактическая публичная цена нашей карточки, подтверждённая в Chrome. «ЦС устарела» — цена сайта была получена до последнего изменения предельной цены. «ЦС не получена» — подтверждённой публичной цены ещё нет. Это сведения об источнике, не статус лестницы.",
    "competitor_min": "Минимальная подтверждённая цена конкурента Ozon за одну штуку с банками; учитывается количество в упаковке.",
    "competitor_name": "Название товара/продавца конкурента Ozon, у которого минимальная подтверждённая цена за штуку.",
    "competitor_url": "Ссылка на карточку Ozon того же конкурента, чья цена минимальна. Двойной щелчок откроет её в Chrome.",
    "wb_min": "Минимальная цена конкурента Wildberries за штуку: цена из наблюдения не старше 24 часов делится на количество штук в упаковке WB. Более старые цены не участвуют в сравнении и доступны в истории «Цены → Конкуренты WB». Автоматический сбор пока не подключён.",
    "wb_name": "Название/продавец WB-карточки с минимальной подтверждённой ценой за штуку.",
    "wb_url": "Ссылка на WB-карточку конкурента с минимальной подтверждённой ценой за штуку. Двойной щелчок открывает её в Chrome.",
    "edited": "Проектная новая предельная цена. Двойной щелчок, F2 или Enter открывает поле ввода; Enter сохраняет, Esc отменяет. Исходные цены Ozon и отчёты не изменяются.",
    "expected_site_price": "Ожидаемая цена сайта — прогноз нашей публичной цены Ozon при вводе новой предельной цены: новая цена × текущая цена сайта / текущая предельная цена. Если новая цена не задана, используется текущая.",
    "dumping_price": "Демпинг — рекомендуемая ПРЕДЕЛЬНАЯ цена продавца за нашу упаковку, при которой ожидаемая цена сайта за штуку будет примерно на 1 ₽ ниже минимальной цены конкурента Ozon. Расчёт: (минимум конкурента за шт. − 1 ₽) × наша упаковка × текущая предельная цена / текущая цена сайта, затем обычное математическое округление до целого рубля (0,50 и выше — вверх: 1,51→2). Итог ограничивается соседними ступенями той же категории, чтобы строгая лестница сохранялась: значение должно быть выше предыдущей и строго ниже следующей цены с учётом проектных НПЦ. Если после округления рекомендация выше следующей ступени, она уменьшается до максимального целого ниже неё. Если допустимого целого между ступенями нет — прочерк. Нужны актуальные предельная цена и цена сайта; это только ориентир. Подробности расчёта и ограничения — в столбце «Пояснение ДМП».",
    "dumping_note": "Пояснение к столбцу ДМП, не к проверке лестницы. «ограничен лестницей: рынок 176 → итог 166 ₽» — рыночная рекомендация после округления была176 ₽, но ради строгого роста цен с объёмом уменьшена до итоговой166 ₽. «нет допустимой цены по лестнице» — рыночная рекомендация не выше предыдущей ступени либо между соседями нет допустимого целого; ДМП не рекомендуется (прочерк). «без ограничений лестницы» — ДМП равен рыночной округлённой рекомендации. Прочерк — ДМП не рассчитан из-за отсутствия нужных цен или конкурента.",
    "current_profitability": "ТД — текущая фактическая доходность за выбранный период, как в «Обзоре». Н/П — нет продаж.",
    "current_average_price": "Текущая средняя цена — средняя цена периода ÷ предельная цена периода × текущая предельная цена. Как в «Обзоре». Вес ПЦ за период равен числу проданных штук за вычетом возвратов. Скидка за количество уже входит в среднюю цену продажи. Знак ≈ означает, что ПЦ за период оценочная. Расчёт можно проверить на вкладке «Предельные цены» → «ПЦ за отчёты».",
    "planned_profitability": "ПД — текущая средняя доходность за выбранный период при введённой НПЦ (проектной новой предельной цене). Если НПЦ не введена, берётся текущая предельная цена продавца. Ожидаемая средняя цена продажи = НПЦ (или текущая предельная цена) × средняя цена периода ÷ предельная цена периода. Это переносит фактический средний коэффициент скидки периода на новую цену. Затем доходность = чистая прибыль при цене продажи, равной ожидаемой средней цене, ÷ себестоимость проданного × 100%; комиссии, баллы и налоги пересчитываются по логике «Сценария». Н/П — нет продаж; «Нет себестоимости» — нет себестоимости. При вводе или сбросе НПЦ ПД пересчитывается сразу.",
    "status": "Только результат проверки роста цены с объёмом в категории: «в лестнице», «не выше предыдущего … л», «не ниже следующего … л» или «нет предельной цены». Сюда НЕ добавляются пояснения ДМП — они в отдельном столбце «Пояснение ДМП». Красный текст — нарушение или сосед нарушителя; синий текст — допустимая новая цена. Жёлтый фон строки — минимальная цена конкурента ниже нашей текущей подтверждённой цены сайта за штуку (не предельной цены и не проектной НПЦ). Если цена сайта неизвестна или устарела, жёлтой подсветки нет.",
}
ALL_LADDER_CATEGORIES = "Все категории"
ALL_LADDER_STATES = "Все строки"


class PriceLadderTab(ttk.Frame):
    def __init__(self, app, monitor=None):
        super().__init__(app.cost_catalog_tabs, padding=6)
        self.app = app
        self.rows = []
        self.editor = None
        self.editor_index = None
        self.all_rows = []
        self.profitability_by_article = {}
        self.estimated_articles = set()
        self.current_average_by_article = {}
        self.sort_column = None
        self.sort_descending = False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)
        ttk.Label(self, text="Лестница цен", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(4, 2))
        self.note = ttk.Label(
            self, style="Muted.TLabel", wraplength=1120, justify="left",
            text="Внутри категории предельная цена должна строго расти с объёмом. "
                 "Красные строки нарушают лестницу; синие — цена заменена вашим значением и в лестницу вписывается. "
                 "Жёлтый фон — конкурент дешевле нашей текущей подтверждённой цены сайта за штуку "
                 "(сравнение не с предельной ценой и не с проектной НПЦ; без актуальной цены сайта подсветки нет). "
                 "Новая цена редактируется двойным щелчком по ней или кнопкой ниже. "
                 "Двойной щелчок по артикулу открывает нашу карточку Ozon в Chrome. "
                 "Двойной щелчок по ссылке конкурента Ozon открывает его карточку в Chrome. "
                 "Проектное значение хранится отдельно и не меняет исходные предельные цены и отчёты.",
        )
        self.note.grid(row=1, column=0, sticky="w", pady=(0, 3))
        self.updated_var = ttk.Label(self, style="Muted.TLabel", wraplength=1120, justify="left")
        self.updated_var.grid(row=2, column=0, sticky="w", pady=(0, 6))
        period_bar = ttk.Frame(self)
        period_bar.grid(row=3, column=0, sticky="w", pady=(0, 5))
        ttk.Label(period_bar, text="Период для ТД/ПД и текущей средней цены:").pack(side="left")
        # None — как в «Обзоре»; set[int] — независимый выбор отчётов для лестницы.
        self.period_run_ids: set[int] | None = None
        self.period_button_var = tk.StringVar(master=self, value="как в Обзоре")
        self.period_button = ttk.Button(
            period_bar, textvariable=self.period_button_var, command=self.choose_periods, width=62,
        )
        self.period_button.pack(side="left", padx=(5, 6))
        self.period_reset_button = ttk.Button(
            period_bar, text="Как в Обзоре", command=self.follow_overview_period,
        )
        self.period_reset_button.pack(side="left")
        ttk.Label(
            period_bar, style="Muted.TLabel",
            text="Можно выбрать один или несколько отчётов: ТД, ПД и текущая средняя цена пересчитаются только в лестнице.",
        ).pack(side="left", padx=(8, 0))
        from .overview_column_settings import normalize_column_preferences
        self.column_preferences = normalize_column_preferences(
            app.db.get_setting(LADDER_COLUMNS_SETTING, ""), LADDER_COLUMN_SPECS,
        )
        self._migrate_new_columns(app.db.get_setting(LADDER_COLUMNS_SETTING, ""))
        controls = ttk.Frame(self)
        controls.grid(row=4, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(controls, text="Категория:").pack(side="left")
        self.category_var = tk.StringVar(master=self, value=ALL_LADDER_CATEGORIES)
        self.category_box = ttk.Combobox(controls, textvariable=self.category_var, state="readonly", width=23,
                                         values=(ALL_LADDER_CATEGORIES,))
        self.category_box.pack(side="left", padx=(4, 10)); self.category_box.bind("<<ComboboxSelected>>", lambda _e: self._render_rows())
        ttk.Label(controls, text="Показать:").pack(side="left")
        self.state_var = tk.StringVar(master=self, value=ALL_LADDER_STATES)
        self.state_box = ttk.Combobox(controls, textvariable=self.state_var, state="readonly", width=18,
                                      values=(ALL_LADDER_STATES, "Нарушения", "Заменённые", "Без цены"))
        self.state_box.pack(side="left", padx=(4, 10)); self.state_box.bind("<<ComboboxSelected>>", lambda _e: self._render_rows())
        ttk.Label(controls, text="Артикул / товар:").pack(side="left")
        self.search_var = tk.StringVar(master=self)
        self.search_entry = ttk.Entry(controls, textvariable=self.search_var, width=22)
        self.search_entry.pack(side="left", padx=(4, 10)); self.search_var.trace_add("write", lambda *_: self._render_rows())
        self.columns_button = ttk.Button(controls, text="Настроить столбцы…", command=self.open_column_settings)
        self.columns_button.pack(side="left")
        self.count_var = tk.StringVar(master=self)
        ttk.Label(controls, textvariable=self.count_var, style="Muted.TLabel").pack(side="left", padx=(10, 0))
        self.tree = app._create_tree(
            self, [c for c, _t, _w in LADDER_COLUMN_SPECS], [t for _c, t, _w in LADDER_COLUMN_SPECS], row=4,
            widths=[w for _c, _t, w in LADDER_COLUMN_SPECS], height=15,
        )
        self.tree.master.grid_configure(row=5)
        self.tree.heading_descriptions = dict(LADDER_HEADING_TOOLTIPS)
        for col, text, _w in LADDER_COLUMN_SPECS:
            if col in ("article", "volume", "pack_qty", "ceiling", "competitor_min", "wb_min", "edited", "expected_site_price", "dumping_price", "competitor_name", "wb_name"):
                self.tree.heading(col, command=lambda c=col: self.sort_by(c))
        self._apply_column_preferences()
        self.tree.tag_configure("violation", foreground="#d9534f")
        self.tree.tag_configure("replaced", foreground="#3b8eea")
        self.tree.tag_configure("competitor_lower", background="#806a00")
        self.tree.bind("<Double-1>", self._double_click)
        self.tree.bind("<F2>", lambda _e: self.edit_selected())
        self.tree.bind("<Return>", lambda _e: self.edit_selected())
        bar = ttk.Frame(self)
        bar.grid(row=6, column=0, sticky="w", pady=(6, 0))
        self.edit_button = ttk.Button(bar, text="Изменить цену выбранного…", command=self.edit_selected)
        self.edit_button.pack(side="left", padx=(0, 6))
        self.reset_button = ttk.Button(bar, text="Вернуть исходную", command=self.reset_selected)
        self.reset_button.pack(side="left", padx=(0, 6))
        self.reset_all_button = ttk.Button(bar, text="Сбросить все новые цены", command=self.reset_all)
        self.reset_all_button.pack(side="left", padx=(0, 6))
        self.refresh_button = ttk.Button(bar, text="Обновить предельные цены", command=self.refresh_prices)
        self.refresh_button.pack(side="left", padx=(0, 10))
        self.upload_button = ttk.Button(bar, text="Выгрузить новые цены в Ozon…", command=self.upload_prices_to_ozon)
        self.upload_button.pack(side="left", padx=(0, 10))
        ttk.Label(bar, text="Получает наши актуальные цены через Ozon API и пересчитывает лестницу.",
                  style="Muted.TLabel").pack(side="left")
        self._waiting_prices = False
        self._browser_confirmation_job = None
        self.refresh()

    @staticmethod
    def _price(value):
        return "—" if value is None else f"{value:.2f}".replace(".", ",")

    def _show_timestamp(self):
        """Show source confirmation times, not the time the ladder was opened."""
        from .price_monitor_storage import latest_prices

        account = self.app.price_monitor.account_id
        checks = {"seller": [], "site": []}
        if account:
            for row in latest_prices(self.app.db, account):
                if row["kind"] == "seller":
                    checks["seller"].append(datetime.fromisoformat(row["confirmed_at"]))
        for row in self.all_rows:
            if row.site_price is not None and row.site_checked_at:
                checks["site"].append(datetime.fromisoformat(row.site_checked_at))

        def shown(kind):
            return max(checks[kind]).astimezone().strftime("%d.%m.%Y %H:%M") if checks[kind] else "нет данных"

        text = f"Последняя проверка Ozon: ПЦ — {shown('seller')}; подтверждённая ЦС — {shown('site')}."
        stale = sum(row.site_price_stale for row in self.all_rows)
        if stale:
            text += f" ЦС устарела после изменения ПЦ у {stale} товаров; пересчёт по ней скрыт."
        missing = sum(row.ceiling is not None and row.site_price is None for row in self.all_rows)
        if missing > stale:
            text += f" ЦС ещё не получена для {missing - stale} товаров."
        unchanged = sum(row.site_change_unconfirmed for row in self.all_rows)
        if unchanged:
            text += f" После изменения ПЦ сайт пока показывает прежнюю цену у {unchanged} товаров."
        self.updated_var.configure(text=text)

    def _migrate_new_columns(self, raw):
        """Старые сохранённые настройки: вставить новые столбцы конкурентов рядом с ценой."""
        if not raw:
            return
        try:
            data = json.loads(raw)
            items = data.get("columns", []) if isinstance(data, dict) else data
            old_ids = [str(item.get("id", "")) for item in items if isinstance(item, dict)]
        except (TypeError, ValueError):
            return
        managed = (LADDER_EXPECTED_SITE_COLUMN, LADDER_DUMPING_COLUMN, LADDER_DUMPING_NOTE_COLUMN, *LADDER_PROFITABILITY_COLUMNS)
        missing = [c for c in ("pack_qty", "site_price", "site_source_note", *LADDER_COMPETITOR_COLUMNS, *managed, LADDER_CURRENT_AVERAGE_COLUMN) if c not in old_ids]
        if not missing:
            return
        by_id = {p.column_id: p for p in self.column_preferences}
        ordered = [p for p in self.column_preferences if p.column_id not in missing]
        if "pack_qty" in missing:
            pack = by_id["pack_qty"]
            if "volume" in old_ids:
                ordered.insert(next(i for i, p in enumerate(ordered) if p.column_id == "volume") + 1, pack)
            elif "article" in old_ids:
                ordered.insert(next(i for i, p in enumerate(ordered) if p.column_id == "article"), pack)
            else:
                ordered.insert(0, pack)
        if "site_price" in missing:
            site = by_id["site_price"]
            if "ceiling" in old_ids:
                ordered.insert(next(i for i, p in enumerate(ordered) if p.column_id == "ceiling") + 1, site)
            else:
                ordered.append(site)
        if "site_source_note" in missing:
            source = by_id["site_source_note"]
            at = next(i for i, p in enumerate(ordered) if p.column_id == "site_price") + 1
            ordered.insert(at, source)
        if any(c in missing for c in LADDER_COMPETITOR_COLUMNS) and "competitor_min" in old_ids:
            missing_comp = [c for c in LADDER_COMPETITOR_COLUMNS if c in missing]
            at = next(i for i, p in enumerate(ordered) if p.column_id == "competitor_min") + 1
            ordered[at:at] = [by_id[c] for c in missing_comp]
        if any(c in missing for c in managed) and "edited" in old_ids:
            ordered = [p for p in ordered if p.column_id not in set(managed)]
            at = next(i for i, p in enumerate(ordered) if p.column_id == "edited") + 1
            ordered[at:at] = [by_id[c] for c in managed]
        if LADDER_CURRENT_AVERAGE_COLUMN in missing:
            average = by_id[LADDER_CURRENT_AVERAGE_COLUMN]
            target = next((i for i, p in enumerate(ordered) if p.column_id == "current_profitability"), None)
            if target is None:
                target = next((i for i, p in enumerate(ordered) if p.column_id == "planned_profitability"), None)
            if target is None:
                target = next((i for i, p in enumerate(ordered) if p.column_id == "dumping_note"), None)
                if target is not None:
                    target += 1
            if target is None:
                target = next((i for i, p in enumerate(ordered) if p.column_id == "edited"), None)
                if target is not None:
                    target += 1
            if target is None:
                target = len(ordered)
            ordered.insert(target, average)
        present = {p.column_id for p in ordered}
        ordered.extend(by_id[c] for c in missing if c not in present)
        self.column_preferences = ordered
        from .overview_column_settings import serialize_column_preferences
        self.app.db.set_setting(LADDER_COLUMNS_SETTING, serialize_column_preferences(ordered, LADDER_COLUMN_SPECS))

    def _apply_column_preferences(self):
        from .overview_column_settings import visible_column_ids
        self._visible_columns = visible_column_ids(self.column_preferences)
        self.tree.configure(displaycolumns=self._visible_columns)

    def open_column_settings(self):
        from .overview_column_settings import OverviewColumnDialog, normalize_column_preferences, serialize_column_preferences
        headings = {c: t for c, t, _w in LADDER_COLUMN_SPECS}
        dialog = OverviewColumnDialog(self.winfo_toplevel(), self.column_preferences, headings,
                                      column_specs=LADDER_COLUMN_SPECS, section_title="Лестница цен")
        self.wait_window(dialog)
        if not dialog.confirmed:
            return
        try:
            payload = serialize_column_preferences(dialog.preferences, LADDER_COLUMN_SPECS)
            self.app.db.set_setting(LADDER_COLUMNS_SETTING, payload)
        except Exception as exc:
            messagebox.showerror("Настройка столбцов", str(exc), parent=self)
            return
        self.column_preferences = normalize_column_preferences(payload, LADDER_COLUMN_SPECS)
        self._apply_column_preferences()

    def sort_by(self, column):
        if self.sort_column == column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column, self.sort_descending = column, False
        self._render_rows()

    def _render_rows(self):
        rows = list(self.all_rows)
        category = self.category_var.get()
        if category != ALL_LADDER_CATEGORIES:
            rows = [r for r in rows if r.category == category]
        query = self.search_var.get().strip().casefold()
        if query:
            rows = [r for r in rows if query in r.article.casefold() or query in r.name.casefold()
                    or query in (r.competitor_name or "").casefold() or query in (r.wb_name or "").casefold()]
        state = self.state_var.get()
        if state == "Нарушения":
            rows = [r for r in rows if r.violation]
        elif state == "Заменённые":
            rows = [r for r in rows if r.edited is not None and r.edited != r.ceiling]
        elif state == "Без цены":
            rows = [r for r in rows if r.value is None]
        if self.sort_column:
            col = self.sort_column
            def key(r):
                value = r.article.casefold() if col == "article" else getattr(r, col)
                return (value is None, value if value is not None else 0)
            rows.sort(key=key, reverse=self.sort_descending)
        self.rows = rows
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(rows):
            tag = "violation" if r.violation else ("replaced" if r.edited is not None and r.edited != r.ceiling else "")
            tags = [tag] if tag else []
            if r.competitor_lower:
                tags.append("competitor_lower")
            source_note = ""
            if r.site_price_stale:
                source_note = "ЦС устарела"
            elif r.site_price_source == "Chrome":
                checked = datetime.fromisoformat(r.site_checked_at).astimezone().strftime("%d.%m %H:%M")
                source_note = f"Chrome {checked}"
                if r.site_change_unconfirmed:
                    source_note += "; публичная цена прежняя"
            elif r.site_price_source == "Ozon API":
                source_note = "Ozon API"
            elif r.ceiling is not None and r.site_price is None:
                source_note = "ЦС не получена"
            self.tree.insert("", "end", iid=str(i), tags=tuple(tags), values=(
                r.category, f"{r.volume:g}", "—" if r.pack_qty is None else str(r.pack_qty), r.article, r.name, self._price(r.ceiling),
                self._price(r.site_price), source_note or "—",
                "—" if r.competitor_min is None else f"{r.competitor_min:.2f} ₽/шт.".replace(".", ","),
                r.competitor_name or "—", r.competitor_url or "—",
                self._price(r.wb_min), r.wb_name or "—", r.wb_url or "—",
                self._price(r.edited) if r.edited is not None else "—",
                self._price(r.expected_site_price),
                self._price(r.dumping_price),
                r.dumping_note or "—",
                ("≈ " if r.article in self.estimated_articles else "") + self._price(self.current_average_by_article.get(r.article)),
                *self.profitability_by_article.get(r.article, ("—", "—")),
                r.problem,
            ))
        self.count_var.set(f"Показано {len(rows)} из {len(self.all_rows)}")
        for col, text, _w in LADDER_COLUMN_SPECS:
            arrow = (" ▼" if self.sort_descending else " ▲") if self.sort_column == col else ""
            self.tree.heading(col, text=text + arrow)

    def refresh(self, *, stamp=False):
        self._close_editor()
        self.all_rows = build_ladder(self.app.db, self.app.price_monitor.account_id)
        self._calculate_profitabilities()
        cats = sorted({r.category for r in self.all_rows})
        self.category_box.configure(values=(ALL_LADDER_CATEGORIES, *cats))
        if self.category_var.get() not in (ALL_LADDER_CATEGORIES, *cats):
            self.category_var.set(ALL_LADDER_CATEGORIES)
        self._render_rows()
        self._show_timestamp()

    def _effective_period_run_ids(self) -> list[int]:
        """Выбранный в лестнице набор либо активный набор «Обзора» по умолчанию."""
        existing = {run.id for run in self.app.db.list_runs()}
        if self.period_run_ids is None:
            return [run_id for run_id in self.app._active_report_run_ids() if run_id in existing]
        selected = set(self.period_run_ids) & existing
        self.period_run_ids = selected
        order = {run_id: index for index, run_id in enumerate(self.app._active_report_run_ids())}
        return sorted(selected, key=lambda run_id: (order.get(run_id, len(order)), run_id))

    def _ladder_calculation(self):
        """Расчёт ТД/ПД и текущей средней цены лестницы по её выбранному периоду."""
        from .aggregation import aggregate_calculations

        run_ids = self._effective_period_run_ids()
        if not run_ids:
            return None
        if set(run_ids) == set(self.app._active_report_run_ids()):
            return self.app._active_report_calculation()
        calculations = [self.app.db.load_calculation(run_id) for run_id in run_ids]
        calculations = [item for item in calculations if item is not None]
        if not calculations:
            return None
        if len(calculations) == 1:
            return calculations[0]
        return aggregate_calculations(calculations)

    def choose_periods(self) -> None:
        """Диалог мультивыбора отчётов для доходности этой вкладки."""
        from .ui import OverviewReportSelectionDialog

        runs = self.app.db.list_runs()
        if not runs:
            messagebox.showinfo("Период лестницы", "В истории пока нет отчетов.", parent=self)
            return
        selected = set(self._effective_period_run_ids())
        dialog = OverviewReportSelectionDialog(
            self.app, runs, selected,
            window_title="Периоды для доходности лестницы",
            heading="Периоды отчётов для ТД, ПД и текущей средней цены",
            description=(
                "Отметьте один или несколько отчётов за нужный период. "
                "ТД, ПД (текущая средняя доходность) и текущая средняя цена в «Лестнице цен» "
                "будут рассчитаны по выбранным периодам. Остальные вкладки не изменятся."
            ),
            confirm_label="Применить периоды",
            empty_title="Период лестницы",
        )
        self.app.wait_window(dialog)
        if dialog.confirmed:
            self.period_run_ids = set(dialog.selected_run_ids)
            self.refresh(stamp=False)

    def follow_overview_period(self) -> None:
        """Вернуть синхронизацию ТД/ПД и текущей средней цены с отчётами «Обзора»."""
        if self.period_run_ids is not None:
            self.period_run_ids = None
            self.refresh(stamp=False)

    def _calculate_profitabilities(self):
        """ТД — факт периода; ПД — доходность от новой средней цены при НПЦ."""
        from .overview_current import (
            current_ceiling_prices, current_overview_metrics, planned_overview_metrics,
        )
        from .ui import _calculation_period, _profitability_text, _russian_report_count

        run_ids = self._effective_period_run_ids()
        calculation = self._ladder_calculation()
        if len(run_ids) > 1:
            scope = f"{_calculation_period(calculation)} · {_russian_report_count(len(run_ids))}" if calculation else "нет данных"
        elif len(run_ids) == 1 and calculation is not None:
            scope = _calculation_period(calculation)
        else:
            scope = "нет отчётов"
        if self.period_run_ids is None:
            self.period_button_var.set(f"как в Обзоре — {scope} ▾")
            self.period_reset_button.state(["disabled"])
        else:
            suffix = "отчёт" if len(run_ids) == 1 else "отчётов"
            self.period_button_var.set(f"выбрано: {scope} ({len(run_ids)} {suffix}) ▾")
            self.period_reset_button.state(["!disabled"])
        self.profitability_by_article = {}
        self.estimated_articles = set()
        self.current_average_by_article = {}
        if calculation is None:
            return
        monitor = getattr(self.app, "price_monitor", None)
        account = getattr(monitor, "account_id", None)
        ceiling_now = current_ceiling_prices(self.app.db, account)
        products = {p.article: p for p in calculation.products}
        for row in self.all_rows:
            result = products.get(row.article)
            if result is None:
                continue
            current = _profitability_text(
                result.profitability(calculation.tax_rate),
                units=result.units, cost_sold=result.cost_sold,
            )
            if current == "Нет продаж":
                current = "Н/П"
            metrics = current_overview_metrics(result, calculation.tax_rate, ceiling_now.get(row.article))
            self.current_average_by_article[row.article] = metrics.average_price
            if result.estimated_ceiling and metrics.average_price is not None:
                self.estimated_articles.add(row.article)
            planned = planned_overview_metrics(result, calculation.tax_rate, row.value)
            average_profit = _profitability_text(
                planned.profitability, units=result.units, cost_sold=result.cost_sold,
            )
            if average_profit == "Нет продаж":
                average_profit = "Н/П"
            self.profitability_by_article[row.article] = current, average_profit

    def refresh_prices(self):
        """Запустить получение актуальных цен с Ozon и затем перестроить лестницу."""
        monitor = getattr(self.app, "price_monitor", None)
        if monitor is None or not monitor.credentials:
            messagebox.showwarning("Лестница цен", "Сначала подключите Ozon Seller кнопкой «Настроить API…».", parent=self)
            return
        started = monitor.refresh()
        if not started and not monitor.pending:
            self.app.status_var.set(str(monitor.status.get()))
            return
        self._waiting_prices = True
        self.app.status_var.set("Получаем актуальные наши цены с Ozon…")
        self.after(250, self._poll_price_refresh)

    def upload_prices_to_ozon(self):
        """Выгрузка проектных НПЦ только после явного подтверждения пользователя."""
        from .marketplace_journal import OZON_API, record
        from .price_upload import UPLOAD_OPERATION, build_upload_plan, send_price_changes
        monitor = getattr(self.app, "price_monitor", None)
        if monitor is None or not monitor.credentials:
            record(self.app.db, OZON_API, UPLOAD_OPERATION, "skipped", "Ozon Seller API не подключён.")
            messagebox.showwarning("Выгрузка цен в Ozon", "Сначала подключите Ozon Seller API.", parent=self)
            return
        try:
            plan = build_upload_plan(self.app.db, monitor.account_id)
        except Exception as exc:
            record(self.app.db, OZON_API, UPLOAD_OPERATION, "failed", "Не удалось подготовить выгрузку.", (str(exc),))
            messagebox.showerror("Выгрузка цен в Ozon", str(exc), parent=self)
            return
        if not plan.changes:
            text = "Нет новых проектных НПЦ, отличающихся от текущей предельной цены Ozon."
            if plan.skipped:
                text += "\nПропущено: " + "; ".join(f"{a} — {why}" for a, why in plan.skipped)
            record(self.app.db, OZON_API, UPLOAD_OPERATION, "skipped", text)
            messagebox.showinfo("Выгрузка цен в Ozon", text, parent=self)
            return
        lines = [f"Будет отправлено новых предельных цен (НПЦ): {len(plan.changes)}"]
        for ch in plan.changes[:20]:
            old = "—" if ch.old_price is None else f"{ch.old_price:.2f}".replace(".", ",")
            lines.append(f"{ch.article}: {old} → {ch.new_price:.2f} ₽".replace(".", ","))
        if len(plan.changes) > 20:
            lines.append(f"…и ещё {len(plan.changes)-20}")
        if plan.skipped:
            lines.append("Пропущено: " + "; ".join(f"{a} — {why}" for a, why in plan.skipped))
        if plan.warnings:
            lines.append("\nВНИМАНИЕ: лестница цен нарушена (выгрузка не блокируется):")
            lines.extend(plan.warnings[:15])
        lines += ["", "Будут изменены только цены продавца (price) для наших артикулов.",
                  "Отправка в Ozon произойдёт только после нажатия «OK»."]
        if not messagebox.askokcancel("Выгрузка новых цен в Ozon", "\n".join(lines), parent=self):
            record(self.app.db, OZON_API, UPLOAD_OPERATION, "cancelled", "Отправка отменена пользователем.")
            return
        self.upload_button.configure(state="disabled")
        self.app.status_var.set("Отправляем новые предельные цены в Ozon…")
        self.update_idletasks()
        try:
            from .seller_prices import SellerPriceClient
            result = send_price_changes(SellerPriceClient(monitor.credentials, journal_db=self.app.db), plan.changes,
                                        journal_db=self.app.db, skipped=plan.skipped)
        except Exception as exc:
            note = ("Ozon отклонил запрос." if "HTTP 403" in str(exc) else
                    "Результат отправки не подтверждён. Сверьте цены в Ozon Seller перед повтором.")
            messagebox.showerror("Выгрузка цен в Ozon", f"{note}\n{exc}", parent=self)
            self.app.status_var.set(note)
            return
        finally:
            self.upload_button.configure(state="normal")
        if result.updated:
            try:
                audit = json.loads(self.app.db.get_setting(UPLOADED_SETTING, "{}") or "{}")
            except (TypeError, ValueError):
                audit = {}
            stamps = {ch.article: ch.new_price for ch in plan.changes}
            for article in result.updated:
                if article in stamps:
                    audit[article] = {"price": stamps[article], "at": time.time()}
            self.app.db.set_setting(UPLOADED_SETTING, json.dumps(audit, ensure_ascii=False))
        accepted_prices = {ch.article: ch.new_price for ch in plan.changes if ch.article in set(result.updated)}
        cleared = clear_uploaded_overrides(self.app.db, accepted_prices)
        if cleared:
            self.refresh()
        message = f"Ozon принял обновление: {len(result.updated)}; ошибок: {len(result.failed)}."
        if cleared:
            message += f"\nНовые проектные цены сброшены после успешной выгрузки: {len(cleared)}."
        if result.failed:
            message += "\n" + "\n".join(f"{a}: {err}" for a, err in result.failed[:15])
        if result.failed:
            messagebox.showwarning("Выгрузка цен в Ozon", message, parent=self)
        else:
            messagebox.showinfo("Выгрузка цен в Ozon", message, parent=self)
        reset_note = (f" Проектные НПЦ сброшены: {len(cleared)}." if cleared else
                      " Неподтверждённые проектные НПЦ сохранены для повтора.")
        self.app.status_var.set(message.splitlines()[0] + reset_note + " Обновите цены Ozon для проверки.")

    def _poll_price_refresh(self):
        monitor = getattr(self.app, "price_monitor", None)
        if monitor is None:
            self._waiting_prices = False
            return
        if monitor.pending:
            self.after(250, self._poll_price_refresh)
            return
        self._waiting_prices = False
        status = str(monitor.status.get())
        self.refresh()
        if status.startswith("Проверено"):
            self.app.status_var.set("Цены Ozon получены; лестница пересчитана. " + status)
        elif status.startswith("Частично обновлено"):
            self.app.status_var.set(status)
            self.updated_var.configure(
                text=self.updated_var.cget("text") + " Обновление ЦС не завершено; подробности в статусе.",
            )
            self._queue_browser_confirmation(check_all="Цена сайта не обновилась" in status)
        else:
            self.app.status_var.set("Обновить цены Ozon не удалось: " + status)

    def _queue_browser_confirmation(self, *, check_all: bool):
        """Ask the paired Chrome extension to verify our public prices if API cannot."""
        from .browser_prices import cards

        browser_tab = getattr(self.app, "browser_prices_tab", None)
        if browser_tab is None:
            return
        wanted = {r.article for r in self.all_rows
                  if r.ceiling is not None and (check_all or r.site_price_stale or r.site_price is None)}
        product_ids = {card["product_id"] for card in cards(self.app.db)
                       if card["role"] == "own" and card["article"] in wanted}
        if not product_ids:
            return
        # This job only confirms our own public card prices after updating
        # our seller prices. It is not a competitor collection and must not
        # hand off to Wildberries competitor collection.
        job = browser_tab.request(product_ids=product_ids, follow_wb=False)
        if job:
            self._browser_confirmation_job = job
            self.app.status_var.set(self.app.status_var.get() + " Проверяем наши карточки в Chrome.")
            self.after(4000, self._poll_browser_confirmation)

    def _poll_browser_confirmation(self):
        job_id = self._browser_confirmation_job
        if not job_id or not self.winfo_exists():
            return
        with self.app.db.read() as con:
            job = con.execute("SELECT state FROM browser_price_jobs WHERE id=?", (job_id,)).fetchone()
        if job and job["state"] in ("pending", "running"):
            self.after(4000, self._poll_browser_confirmation)
            return
        self._browser_confirmation_job = None
        self.refresh()
        missing = sum(r.ceiling is not None and r.own_url and r.site_price is None for r in self.all_rows)
        if not job or job["state"] != "done":
            self.app.status_var.set("Проверка наших карточек в Chrome завершилась не полностью; ЦС может быть устаревшей.")
        elif missing:
            self.app.status_var.set(f"Проверка Chrome завершилась; ЦС всё ещё не подтверждена у {missing} товаров.")
        else:
            self.app.status_var.set("Проверка Chrome завершилась; цены сайта в лестнице обновлены.")

    def _column_key(self, x):
        column = self.tree.identify_column(x)
        try:
            # identify_column нумерует видимые столбцы с #1.
            return list(self._visible_columns)[int(column[1:]) - 1]
        except (ValueError, IndexError):
            return ""

    def open_our_link(self, index):
        if not 0 <= index < len(self.rows):
            return
        row = self.rows[index]
        if not row.own_url:
            self.app.status_var.set(f"У нашего товара {row.article} не привязана карточка Ozon.")
            return
        from .chrome_links import ChromeLinkError, open_in_chrome
        try:
            open_in_chrome(row.own_url)
        except ChromeLinkError as exc:
            messagebox.showerror("Лестница цен", str(exc), parent=self)
            return
        self.app.status_var.set(f"Открываю в Chrome нашу карточку Ozon: {row.article} — {row.name}")

    def _double_click(self, event):
        visible = self._column_key(event.x)
        iid = self.tree.identify_row(event.y)
        if visible == "article" and iid:
            self.tree.selection_set(iid)
            self.open_our_link(int(iid))
        elif visible == "edited" and iid:
            self.tree.selection_set(iid)
            self._begin_edit(int(iid))
        elif visible in ("competitor_url", "wb_url") and iid:
            self.tree.selection_set(iid)
            self.open_competitor_link(int(iid), "wb" if visible == "wb_url" else "ozon")

    def open_competitor_link(self, index, marketplace="ozon"):
        """Открыть карточку конкурента-победителя минимума (Ozon — в Chrome)."""
        if not 0 <= index < len(self.rows):
            return
        row = self.rows[index]
        if marketplace == "wb":
            if not row.wb_url:
                self.app.status_var.set("Конкуренты Wildberries ещё не подключены; ссылка WB пока пустая.")
                return
            return
        if not row.competitor_url:
            self.app.status_var.set("У этого товара нет подтверждённой карточки конкурента Ozon со ссылкой.")
            return
        from .chrome_links import ChromeLinkError, open_in_chrome
        try:
            open_in_chrome(row.competitor_url)
        except ChromeLinkError as exc:
            messagebox.showerror("Лестница цен", str(exc), parent=self)
            return
        self.app.status_var.set(f"Открываю в Chrome карточку конкурента Ozon: {row.competitor_name or row.competitor_url}")

    def edit_selected(self):
        sel = self.tree.selection()
        if not sel:
            return "break"
        self._begin_edit(int(sel[0]))
        return "break"

    def _close_editor(self):
        if self.editor is not None:
            try:
                self.editor.destroy()
            except Exception:
                pass
        self.editor = None
        self.editor_index = None

    def _begin_edit(self, index):
        if not 0 <= index < len(self.rows):
            return "break"
        self._close_editor()
        iid = str(index)
        self.tree.see(iid)
        self.tree.update_idletasks()
        try:
            number = list(self._visible_columns).index("edited") + 1
        except ValueError:
            return "break"
        bbox = self.tree.bbox(iid, f"#{number}")
        if not bbox:
            return "break"
        x, y, w, h = bbox
        row = self.rows[index]
        entry = self.editor = ttk.Entry(self.tree)
        # Не обрезаем многозначную цену: поле шире ячейки, но в пределах таблицы.
        viewport = max(1, self.tree.winfo_width())
        w = min(viewport, max(w, 210))
        x = max(0, min(x, viewport - w))
        # Строка Treeview ниже штатного ttk.Entry с внутренним отступом:
        # увеличиваем высоту поля и центрируем его поверх строки, иначе цифры
        # обрезаются снизу.
        original_h = h
        h = max(h, 34)
        viewport_h = max(1, self.tree.winfo_height())
        y = max(0, min(y - (h - original_h) // 2, max(0, viewport_h - h)))
        entry.place(x=x, y=y, width=w, height=h)
        entry.insert(0, f"{row.edited if row.edited is not None else (row.ceiling or '')}".rstrip("0").rstrip(".").replace(".", ","))
        entry.select_range(0, "end")
        entry.focus_set()
        self.editor_index = index
        entry.bind("<Return>", self._commit_editor)
        entry.bind("<KP_Enter>", self._commit_editor)
        entry.bind("<Escape>", lambda _e: self._close_editor())
        entry.bind("<FocusOut>", lambda _e: self.after_idle(self._commit_if_open))
        return "break"

    def _commit_if_open(self):
        if self.editor is not None:
            self._commit_editor()

    def _commit_editor(self, _event=None):
        if self.editor is None:
            return "break"
        index = self.editor_index
        value = self.editor.get()
        self._close_editor()
        try:
            save_override(self.app.db, self.rows[index].article, value)
        except (ValueError, TypeError):
            messagebox.showerror("Лестница цен", "Не удалось сохранить цену. Укажите положительное число, например 199,50.", parent=self)
            return "break"
        self.refresh()
        if self.tree.exists(str(index)):
            self.tree.selection_set(str(index))
        return "break"

    def reset_selected(self):
        sel = self.tree.selection()
        if not sel:
            return
        article = self.rows[int(sel[0])].article
        data = load_overrides(self.app.db)
        data.pop(article, None)
        self.app.db.set_setting(OVERRIDES_SETTING, json.dumps(data, ensure_ascii=False))
        self.refresh()

    def reset_all(self):
        from tkinter import messagebox
        count = len(load_overrides(self.app.db))
        if not count:
            self.app.status_var.set("Проектных новых цен нет — сбрасывать нечего.")
            return
        if not messagebox.askyesno("Лестница цен", f"Вернуть исходные цены всем {count} товарам с проектными заменами?", parent=self):
            return
        clear_overrides(self.app.db)
        self.refresh()
        self.app.status_var.set(f"Все новые цены сброшены: {count} товаров вернулись к исходным ценам.")

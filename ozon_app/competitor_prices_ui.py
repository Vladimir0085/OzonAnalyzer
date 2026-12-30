"""Наши товары, их собственные и конкурентные карточки Ozon с подтверждёнными ценами."""
from __future__ import annotations

import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

from . import browser_prices as prices
from . import wb_prices as wb
from . import competitor_visibility as visibility
from .browser_prices_ui import money, stamp
from . import competitor_checks
from .competitor_stop import collection_state
from .chrome_links import ChromeLinkError, open_in_chrome, open_wb_card_in_chrome


COMPETITOR_COLUMNS_SETTING = "competitor_prices_columns_v1"
COMPETITOR_CATEGORY_SETTING = "competitor_prices_category_v1"
ALL_CATEGORIES = "Все категории"
ALL_PLATFORMS = "Все конкуренты"
PLATFORM_OZON = "Ozon"
PLATFORM_WB = "WB"
COMPETITOR_COLUMN_SPECS = (
    ("article", "Наш артикул", 98),
    ("category", "Категория", 150),
    ("role", "Тип", 86),
    ("state", "Статус проверки", 245),
    ("report", "В отчёт", 70),
    ("ozon", "Ozon ID", 105),
    ("qty", "Шт.", 48),
    ("link", "Ссылка на карточку Ozon", 470),
    ("card", "С банками", 95),
    ("regular", "Другие банки", 100),
    ("unit_card", "С банками / шт.", 105),
    ("unit_regular", "Другие / шт.", 105),
    ("checked", "Проверено", 135),
)


def competitor_groups(db):
    """Return only active catalog products and their mapped competitor cards."""
    return [(product, competitors) for product, _own, competitors in price_groups(db)]


def price_groups(db):
    """Active catalog products with our own cards and competitor cards separately."""
    products = db.list_products(active_only=True)
    own_by_article = {}
    competitors_by_article = {}
    for row in prices.cards(db):
        target = own_by_article if row["role"] == "own" else competitors_by_article
        target.setdefault(row["article"], []).append(row)
    groups = []
    for product in products:
        own = sorted(
            own_by_article.get(product.article, []),
            key=lambda r: (str(r["name"] or "").casefold(), str(r["product_id"])),
        )
        competitors = sorted(
            competitors_by_article.get(product.article, []),
            key=lambda r: (str(r["name"] or "").casefold(), str(r["product_id"])),
        )
        groups.append((product, own, competitors))
    return groups


def product_category(product):
    """Название категории для фильтра; пустая категория не исчезает из списка."""
    return str(getattr(product, "category", "") or "").strip() or "Без категории"


def own_price_status(card, competitors, hidden_count=0):
    """Короткий статус нашей цены в родительской строке, рядом число конкурентов."""
    suffix = f" · конкурентов: {competitors}"
    if hidden_count:
        suffix += f" · скрыто наборов: {hidden_count}"
    if card is None:
        return "Наша цена не настроена" + suffix
    status = check_status_text(card)
    return "Наша цена: " + status[0].lower() + status[1:] + suffix


def cheaper_competitor_cards(own_card, competitors):
    """Конкуренты, чья подтверждённая цена с банками ЗА ШТУКУ ниже нашей.

    Сравниваем целые копейки за единицу: цена_конкурента / его_упаковка
    < наша_цена / наша_упаковка. Умножение на упаковки избавляет от
    ошибок округления; строки без подтверждённой цены не учитываются.
    """
    if own_card is None:
        return []
    own_price = own_card["card_kopecks"]
    own_qty = int(own_card["pack_qty"] or 1)
    if own_price is None or own_qty <= 0:
        return []
    result = []
    for card in competitors:
        price = card["card_kopecks"]
        qty = int(card["pack_qty"] or 1)
        if price is None or qty <= 0:
            continue
        if int(price) * own_qty < int(own_price) * qty:
            result.append(card)
    return result


def check_status_text(card):
    state = card["check_state"] if "check_state" in card.keys() else None
    if state == "pending":
        return "Ожидает проверки в Chrome"
    if state == "running":
        return "Проверяется…"
    if state == "error":
        message = card["check_message"] or "цена не подтверждена"
        if message.startswith("Товар отсутствует"):
            return message
        return "Ошибка: " + message + (" · цена устарела" if card["checked_at"] else "")
    if card["checked_at"] is not None:
        return "Цена подтверждена"
    return "Проверить цену"


class CompetitorCardDialog(tk.Toplevel):
    """Общий диалог нашей карточки или конкурента для одного артикула."""

    def __init__(self, parent, db, article, article_name, record, on_saved, *, role="competitor"):
        super().__init__(parent)
        self.db = db
        self.article = article
        self.article_name = article_name
        self.record = record
        self.on_saved = on_saved
        self.result = None
        self.editing = record is not None
        self.role = str(record["role"]) if self.editing else role
        if self.role not in ("own", "competitor"):
            self.role = "competitor"
        self.transient(parent.winfo_toplevel())
        self.resizable(False, False)
        self.role_var = tk.StringVar(self, "Наш товар" if self.role == "own" else "Конкурент")
        self.link_var = tk.StringVar(self, str(record["url"] if record else ""))
        self.name_var = tk.StringVar(self, str(record["name"] if record else ""))
        self.pack_var = tk.StringVar(self, str(record["pack_qty"] if record else 1))
        self.error = tk.StringVar(self)
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        self.heading_label = ttk.Label(
            body,
            text=("Изменить карточку у товара" if self.editing else "Добавить карточку к товару"),
            style="Section.TLabel",
        )
        self.heading_label.grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(body, text=f"{article} · {article_name}", wraplength=620).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(2, 10)
        )
        ttk.Label(body, text="Ссылка на карточку Ozon или Wildberries:").grid(row=2, column=0, sticky="w", pady=4)
        self.link_entry = ttk.Entry(body, textvariable=self.link_var, width=78)
        self.link_entry.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(body, text="Название / продавец:").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Entry(body, textvariable=self.name_var, width=62).grid(row=3, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(body, text="Штук в упаковке:").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Spinbox(body, textvariable=self.pack_var, from_=1, to=10000, width=10).grid(
            row=4, column=1, sticky="w", padx=(8, 0), pady=4
        )
        ttk.Label(body, text="Тип карточки:").grid(row=5, column=0, sticky="w", pady=4)
        self.role_box = ttk.Combobox(
            body, textvariable=self.role_var, values=("Наш товар", "Конкурент"),
            state="readonly", width=24,
        )
        self.role_box.grid(row=5, column=1, sticky="w", padx=(8, 0), pady=4)
        hint = (
            "Вставьте полную ссылку на карточку Ozon или Wildberries — площадка определится сама. "
            "«Наш товар» — наша собственная карточка, «Конкурент» — карточка другого продавца. "
            "После нажатия «Добавить и проверить» ОА сразу запустит проверку новой карточки: "
            "Ozon — через расширение, WB — через Chrome. Если проверка площадки отключена "
            "в настройках, карточка сохранится без запуска; её можно обновить вручную. "
            "Название можно не заполнять — оно получится из карточки после проверки."
        )
        ttk.Label(body, text=hint, wraplength=680, style="Muted.TLabel").grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(8, 2)
        )
        ttk.Label(body, textvariable=self.error, wraplength=680, foreground="#e06666").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(2, 4)
        )
        buttons = ttk.Frame(body)
        buttons.grid(row=8, column=0, columnspan=2, sticky="e", pady=(10, 0))
        self.submit_button = ttk.Button(
            buttons, text="Сохранить изменения" if self.editing else "Добавить и проверить",
            style="Accent.TButton", command=self.submit,
        )
        self.submit_button.pack(side="left")
        if not self.editing:
            self.manual_button = ttk.Button(buttons, text="Добавить вручную без проверки", command=self.save_manual)
            self.manual_button.pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(side="left", padx=(6, 0))
        self.bind("<Return>", lambda _event: self.submit())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.role_box.bind("<<ComboboxSelected>>", lambda _event: self._update_role_text())
        self._update_role_text()
        self.link_entry.focus_set()
        self.grab_set()

    def _update_role_text(self):
        own = self.role_var.get() == "Наш товар"
        self.title(("Изменить нашу карточку" if self.editing else "Добавить нашу карточку") if own
                   else ("Изменить конкурента" if self.editing else "Добавить конкурента"))
        self.heading_label.configure(
            text=("Изменить нашу карточку" if self.editing else "Добавить нашу карточку к товару") if own
            else ("Изменить конкурента у товара" if self.editing else "Добавить конкурента к товару")
        )

    def _save(self, start_check):
        try:
            raw_url = self.link_var.get().strip()
            if not raw_url:
                raise ValueError("Вставьте полную ссылку на карточку Ozon или Wildberries.")
            if "://" not in raw_url:
                raw_url = "https://" + raw_url
            try:
                product_id, url = prices.card_url(raw_url)
                platform = "ozon"
            except ValueError as ozon_error:
                try:
                    product_id, url = wb.card_url(raw_url)
                    platform = "wb"
                except ValueError:
                    raise ValueError(
                        "Вставьте полную ссылку на карточку Ozon или Wildberries."
                    ) from None
            role = "own" if self.role_var.get() == "Наш товар" else "competitor"
            pack_text = self.pack_var.get().strip()
            if not pack_text.isdecimal():
                raise ValueError("Количество в упаковке должно быть целым числом от 1 до 10000.")
            pack = int(pack_text)
            name = self.name_var.get().strip()
            if platform == "wb":
                if self.editing:
                    raise ValueError(
                        "Нельзя заменить существующую карточку Ozon на WB. "
                        "Удалите старую карточку и добавьте WB-ссылку заново."
                    )
                if role != "competitor":
                    raise ValueError("Карточка Wildberries добавляется только как конкурент.")
                with self.db.read() as con:
                    already_wb = con.execute(
                        "SELECT 1 FROM wb_price_cards WHERE article=? AND nm_id=?",
                        (self.article, product_id),
                    ).fetchone()
                if already_wb:
                    raise ValueError("Этот конкурент WB уже добавлен к выбранному товару.")
                wb.save_card(self.db, self.article, url, name, pack)
                self.result = dict(
                    article=self.article, product_id=product_id, platform="wb",
                    is_new=True, role="competitor", url_changed=False,
                    start_check=bool(start_check),
                )
                callback = self.on_saved
                self.grab_release()
                self.destroy()
                callback(self.result)
                return
            if self.editing and not name:
                raise ValueError("Укажите название или продавца карточки.")
            if not name:
                name = f"Ozon {product_id}"
            old_id = str(self.record["product_id"]) if self.editing else None
            old_role = str(self.record["role"]) if self.editing else None
            with self.db.read() as con:
                already = con.execute(
                    "SELECT 1 FROM browser_price_cards WHERE article=? AND product_id=?",
                    (self.article, product_id),
                ).fetchone()
            if not self.editing and already:
                if role == "own":
                    raise ValueError("Эта наша карточка уже добавлена к выбранному товару. "
                                     "Выберите её строку и нажмите «Изменить нашу карточку».")
                raise ValueError("Этот конкурент уже добавлен к выбранному товару. "
                                 "Выберите его строку и нажмите «Изменить конкурента».")
            if self.editing and product_id != old_id and already:
                raise ValueError("Эта карточка уже привязана к выбранному товару.")
            prices.save_card(self.db, self.article, url, role, name, pack)
            if self.editing and product_id != old_id:
                # Keep history: delete only the old link mapping. If another
                # article also maps this competitor, its mapping stays intact.
                prices.delete_card(self.db, self.article, old_id)
        except (ValueError, OSError) as exc:
            self.error.set(str(exc))
            return
        self.result = dict(
            article=self.article, product_id=product_id, is_new=not self.editing,
            role=role,
            platform="ozon",
            url_changed=bool(self.editing and product_id != old_id),
            start_check=bool(start_check and (not self.editing or product_id != old_id
                                              or role != old_role)),
        )
        callback = self.on_saved
        self.grab_release()
        self.destroy()
        callback(self.result)

    def submit(self):
        self._save(True)

    def save_manual(self):
        self._save(False)


class CompetitorPricesTab(ttk.Frame):
    """Вкладка «Справочник цен → Цены конкурентов»."""

    def __init__(self, app, parent):
        super().__init__(parent, padding=8)
        self.app = app
        self.status = tk.StringVar(self)
        self.search = tk.StringVar(self)
        self.category = tk.StringVar(
            self, self.app.db.get_setting(COMPETITOR_CATEGORY_SETTING, ALL_CATEGORIES) or ALL_CATEGORIES,
        )
        self.platform = tk.StringVar(self, ALL_PLATFORMS)
        self.wb_tab = None
        self._stop_requested = False
        self.rows = {}
        self._signature = None
        self._shown_count = 0
        self._timer = None
        self._dialog = None
        from .overview_column_settings import normalize_column_preferences
        self.column_preferences = normalize_column_preferences(
            self.app.db.get_setting(COMPETITOR_COLUMNS_SETTING, ""),
            COMPETITOR_COLUMN_SPECS,
        )

        ttk.Label(self, text="Цены конкурентов", style="Section.TLabel").pack(anchor="w")
        ttk.Label(
            self,
            text=(
                "Наши товары — только активные позиции из «Справочника цен» (не в архиве). "
                "В строке нашего товара показаны ссылка на нашу карточку и наши последние "
                "подтверждённые публичные цены; ниже — карточки конкурентов. Выберите наш "
                "товар и добавьте нашу карточку или конкурента по ссылке. Выберите строку "
                "карточки, чтобы изменить или удалить её. Двойной щелчок открывает карточку "
                "в браузере."
            ),
            wraplength=1500,
        ).pack(anchor="w", pady=(3, 6))

        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=(0, 4))
        ttk.Label(controls, text="Категория:").pack(side="left")
        self.category_box = ttk.Combobox(
            controls, textvariable=self.category, values=(ALL_CATEGORIES,),
            state="readonly", width=24,
        )
        self.category_box.pack(side="left", padx=(6, 10))
        self.category_box.bind("<<ComboboxSelected>>", self._category_changed)
        ttk.Label(controls, text="Площадка:").pack(side="left")
        self.platform_box = ttk.Combobox(
            controls, textvariable=self.platform,
            values=(ALL_PLATFORMS, PLATFORM_OZON, PLATFORM_WB), state="readonly", width=17,
        )
        self.platform_box.pack(side="left", padx=(6, 10))
        self.platform_box.bind("<<ComboboxSelected>>", lambda _event: self.refresh(force=True))
        ttk.Label(controls, text="Поиск:").pack(side="left")
        ttk.Entry(controls, textvariable=self.search, width=26).pack(side="left", padx=(6, 8))
        self.check_button = ttk.Button(controls, text="Проверить цены сейчас", command=self.check_now)
        self.check_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="Остановить проверку цен", command=self.stop_check, state="disabled")
        self.stop_button.pack(side="left", padx=(4, 0))
        ttk.Button(controls, text="Перечитать из ОА", command=lambda: self.refresh(force=True)).pack(side="left", padx=(4, 0))
        self.open_button = ttk.Button(controls, text="Открыть ссылку конкурента", command=self.open_selected)
        self.open_button.pack(side="left", padx=(8, 0))
        self.columns_button = ttk.Button(controls, text="Настроить столбцы…", command=self.open_column_settings)
        self.columns_button.pack(side="left", padx=(8, 0))

        actions = ttk.Frame(self)
        actions.pack(fill="x", pady=(0, 4))
        self.add_button = ttk.Button(
            actions, text="Добавить конкурента к выбранному товару", style="Accent.TButton",
            command=self.add_competitor,
        )
        self.add_button.pack(side="left")
        self.add_own_button = ttk.Button(
            actions, text="Добавить нашу карточку", command=self.add_own_card,
        )
        self.add_own_button.pack(side="left", padx=(6, 0))
        self.edit_button = ttk.Button(actions, text="Изменить конкурента", command=self.edit_competitor)
        self.edit_button.pack(side="left", padx=(6, 0))
        self.delete_button = ttk.Button(actions, text="Удалить конкурента", command=self.delete_competitor)
        self.delete_button.pack(side="left", padx=(6, 0))
        self.wb_actions = ttk.Frame(self)
        self.wb_history_button = ttk.Button(self.wb_actions, text="История…", command=self.wb_show_history)
        self.wb_history_button.pack(side="left", padx=(6, 0))
        self.wb_selected_button = ttk.Button(self.wb_actions, text="Обновить выбранного конкурента", command=self.wb_check_selected)
        self.wb_selected_button.pack(side="left", padx=(6, 0))
        self.wb_all_button = ttk.Button(self.wb_actions, text="Обновить всех конкурентов", command=self.wb_check_all)
        self.wb_all_button.pack(side="left", padx=(6, 0))
        self.ozon_actions = ttk.Frame(self)
        self.ozon_history_button = ttk.Button(self.ozon_actions, text="История…", command=self.ozon_show_history)
        self.ozon_history_button.pack(side="left")
        self.ozon_selected_button = ttk.Button(self.ozon_actions, text="Обновить выбранного конкурента", command=self.ozon_check_selected)
        self.ozon_selected_button.pack(side="left", padx=(6, 0))
        self.ozon_all_button = ttk.Button(self.ozon_actions, text="Обновить всех конкурентов", command=self.ozon_check_all)
        self.ozon_all_button.pack(side="left", padx=(6, 0))
        self.status_label = ttk.Label(self, textvariable=self.status)
        self.status_label.pack(anchor="w", pady=(2, 6))

        table = ttk.Frame(self)
        table.pack(fill="both", expand=True)
        cols = tuple(column_id for column_id, _heading, _width in COMPETITOR_COLUMN_SPECS)
        self.tree = ttk.Treeview(table, columns=cols, show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="Наш товар → товары конкурентов")
        self.tree.column("#0", width=300, minwidth=190, stretch=False)
        for col, label, width in COMPETITOR_COLUMN_SPECS:
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, minwidth=42, stretch=col in ("link", "state"))
        vscroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        hscroll = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vscroll.set, xscrollcommand=hscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")
        hscroll.grid(row=1, column=0, sticky="ew")
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree.tag_configure("own", font=("Segoe UI", 10, "bold"))
        colors = getattr(self.app, "colors", None) or {}
        self.tree.tag_configure("own_cheaper", foreground=colors.get("negative", "#F1707B"))
        self.tree.tag_configure("empty", foreground="#b0b0b0")
        self.tree.tag_configure("hidden_group", foreground="#9a9a9a")
        self.tree.tag_configure("hidden_card", foreground="#9a9a9a")
        self.tree.tag_configure("manual_report", foreground="#5eb0ff")
        self.tree.bind("<Double-1>", self._double_click)
        self.tree.bind("<Button-1>", self._on_report_click, add="+")
        self.tree.bind("<space>", self._on_report_key, add="+")
        self.tree.bind("<<TreeviewSelect>>", self._sync_actions, add="+")
        self.search.trace_add("write", lambda *_: self.refresh(force=True))
        self.bind("<Destroy>", self._destroyed, add="+")
        self._apply_column_preferences()
        self._sync_actions()
        self._timer = self.after(500, self._poll)

    def attach_wb(self, wb_tab):
        """Reuse the WB dialogs and collector inside the existing competitor tab."""
        self.wb_tab = wb_tab
        self.wb_tab.check_status.trace_add("write", lambda *_: self.refresh(force=True))
        self.refresh(force=True)

    def _apply_column_preferences(self):
        from .overview_column_settings import visible_column_ids
        self.tree.configure(displaycolumns=visible_column_ids(self.column_preferences))

    def _save_category(self):
        try:
            self.app.db.set_setting(COMPETITOR_CATEGORY_SETTING, self.category.get())
        except Exception as exc:
            messagebox.showerror("Фильтр по категории", str(exc), parent=self)

    def _category_changed(self, _event=None):
        values = tuple(self.category_box.cget("values") or ())
        if self.category.get() not in values:
            self.category.set(ALL_CATEGORIES)
        self._save_category()
        self.refresh(force=True)

    def open_column_settings(self):
        from .overview_column_settings import (
            OverviewColumnDialog,
            normalize_column_preferences,
            serialize_column_preferences,
        )
        headings = {column_id: heading for column_id, heading, _width in COMPETITOR_COLUMN_SPECS}
        dialog = OverviewColumnDialog(
            self.winfo_toplevel(),
            self.column_preferences,
            headings,
            column_specs=COMPETITOR_COLUMN_SPECS,
            section_title="Цены конкурентов",
        )
        self._column_dialog = dialog
        self.wait_window(dialog)
        self._column_dialog = None
        if not dialog.confirmed:
            return
        try:
            payload = serialize_column_preferences(dialog.preferences, COMPETITOR_COLUMN_SPECS)
            self.app.db.set_setting(COMPETITOR_COLUMNS_SETTING, payload)
        except Exception as exc:
            messagebox.showerror("Настройка столбцов", str(exc), parent=self)
            return
        self.column_preferences = normalize_column_preferences(payload, COMPETITOR_COLUMN_SPECS)
        self._apply_column_preferences()
        self.status.set("Настройка столбцов «Цены конкурентов» сохранена. " + self.status.get())
        self.refresh(force=True)

    def _destroyed(self, event):
        if event.widget is self and self._timer:
            self.after_cancel(self._timer)
            self._timer = None

    def _poll(self):
        self._timer = None
        try:
            if (self.app.notebook.select() == str(self.app.cost_catalog_tab)
                    and self.master.select() == str(self)):
                self.refresh()
        except tk.TclError:
            return
        self._timer = self.after(750, self._poll)

    def _signature_now(self, groups):
        keys = ("article", "product_id", "name", "pack_qty", "url", "role", "checked_at",
                "card_kopecks", "regular_kopecks", "active", "check_state", "check_message", "check_updated")
        return tuple(
            (p.article, p.name, p.category,
             tuple(tuple(c[k] for k in keys) for c in own),
             tuple(tuple(c[k] for k in keys) for c in linked))
            for p, own, linked in groups
        )

    def _selected(self):
        selected = self.tree.selection()
        return self.rows.get(selected[0]) if selected else None

    def _selected_card(self):
        row = self._selected()
        if not row:
            return None
        if row.get("kind") == "card":
            return row.get("card")
        if row.get("kind") == "own":
            return row.get("own_card")
        return None

    def _selected_wb(self):
        row = self._selected()
        return row.get("card") if row and row.get("kind") == "wb" else None

    def _sync_actions(self, _event=None):
        row = self._selected()
        kind = row.get("kind") if row else None
        wb_selected = kind == "wb"
        wb_mode = self.platform.get() == PLATFORM_WB
        ozon_selected = kind == "card"
        ozon_mode = self.platform.get() == PLATFORM_OZON
        ozon_on = competitor_checks.ozon_enabled(self.app.db)
        wb_on = competitor_checks.wb_enabled(self.app.db)
        self.check_button.configure(state="normal" if ((wb_mode and wb_on) or (not wb_mode and (ozon_on or (self.platform.get() == ALL_PLATFORMS and wb_on)))) else "disabled")
        try:
            ozon_active, background = collection_state(self.app.db)
        except Exception:
            # Keep Stop usable when the worker is briefly committing observations.
            ozon_active, background = True, None
        self._wb_progress = background
        manual = self.wb_tab is not None and self.wb_tab._check_job is not None
        active = ozon_active or manual or bool(background)
        if not active:
            self._stop_requested = False
        self.stop_button.configure(state="normal" if active and not self._stop_requested else "disabled",
                                   text="Останавливаем…" if self._stop_requested else "Остановить проверку цен")
        if active:
            self.check_button.configure(state="disabled")
        if not wb_on:
            self.wb_all_button.configure(state="disabled")
            self.wb_selected_button.configure(state="disabled")
        if wb_mode or wb_selected:
            if not self.wb_actions.winfo_manager():
                self.wb_actions.pack(fill="x", pady=(0, 4), before=self.status_label)
        elif self.wb_actions.winfo_manager():
            self.wb_actions.pack_forget()
        if ozon_mode or ozon_selected:
            if not self.ozon_actions.winfo_manager():
                self.ozon_actions.pack(fill="x", pady=(0, 4), before=self.status_label)
        elif self.ozon_actions.winfo_manager():
            self.ozon_actions.pack_forget()
        self.add_button.configure(state="normal" if kind == "own" else "disabled")
        self.add_button.configure(text="Добавить конкурента к выбранному товару")
        self.add_own_button.configure(state="normal" if kind == "own" and not wb_mode else "disabled")
        card = self._selected_card()
        for button in (self.edit_button, self.delete_button, self.open_button):
            button.configure(state="normal" if card is not None or wb_selected else "disabled")
        self.wb_history_button.configure(state="normal" if wb_selected else "disabled")
        self.wb_selected_button.configure(state="normal" if wb_selected and wb_on else "disabled")
        self.wb_all_button.configure(state="normal" if self.wb_tab is not None and wb_on else "disabled")
        self.ozon_history_button.configure(state="normal" if ozon_selected else "disabled")
        enabled_request = bool(self.app.browser_prices_tab is not None and ozon_on)
        self.ozon_selected_button.configure(state="normal" if ozon_selected and enabled_request else "disabled")
        self.ozon_all_button.configure(state="normal" if enabled_request else "disabled")
        if active:
            for button in (self.ozon_all_button, self.ozon_selected_button, self.wb_selected_button, self.wb_all_button):
                button.configure(state="disabled")
        if wb_selected:
            self.edit_button.configure(text="Изменить конкурента")
            self.delete_button.configure(text="Удалить конкурента")
            self.open_button.configure(text="Открыть ссылку конкурента")
            return
        if card is not None and card["role"] == "own":
            self.edit_button.configure(text="Изменить нашу карточку")
            self.delete_button.configure(text="Удалить нашу карточку")
            self.open_button.configure(text="Открыть нашу ссылку")
        else:
            self.edit_button.configure(text="Изменить конкурента")
            self.delete_button.configure(text="Удалить конкурента")
            self.open_button.configure(text="Открыть ссылку конкурента")

    def refresh(self, force=False):
        try:
            groups = price_groups(self.app.db)
            ozon_selected = visibility.ozon_selections(self.app.db)
            wb_selected = visibility.wb_selections(self.app.db)
            wb_links = wb.cards(self.app.db)
            wb_latest = wb.latest_prices(self.app.db)
            wb_by_article = {
                article: list(selection.active) for article, selection in wb_selected.items()
            }
            platform = self.platform.get()
            show_ozon = platform != PLATFORM_WB
            show_wb = platform != PLATFORM_OZON
            categories = (ALL_CATEGORIES, *sorted(
                {product_category(product) for product, _own, _linked in groups}, key=str.casefold,
            ))
            if tuple(self.category_box.cget("values") or ()) != categories:
                self.category_box.configure(values=categories)
            selected_category = self.category.get().strip()
            if selected_category not in categories:
                selected_category = ALL_CATEGORIES
                self.category.set(selected_category)
                self._save_category()
            sig = (str(self.app.db.path), self._signature_now(groups), platform,
                   tuple(tuple(row) for row in wb_links),
                   tuple(tuple(row) for row in wb_latest.values()))
            if sig == self._signature and not force:
                self._sync_actions()
                self._update_status(groups, wb_links)
                return
            self._signature = sig
            self.check_button.configure(text="Проверить цены сейчас")
            # Keep the familiar Ozon headings in the default, combined view.
            headings = {
                "ozon": "WB ID" if platform == PLATFORM_WB else "Ozon ID",
                "link": "Ссылка на карточку WB" if platform == PLATFORM_WB else "Ссылка на карточку Ozon",
                "card": "С кошельком" if platform == PLATFORM_WB else "С банками",
                "regular": "Без кошелька" if platform == PLATFORM_WB else "Другие банки",
                "unit_card": "С кошельком / шт." if platform == PLATFORM_WB else "С банками / шт.",
                "unit_regular": "Без кошелька / шт." if platform == PLATFORM_WB else "Другие / шт.",
            }
            for column, title in headings.items():
                self.tree.heading(column, text=title)
            query = self.search.get().strip().casefold()
            old_open = {iid for iid in self.rows if self.tree.exists(iid) and self.tree.item(iid, "open")}
            selected = self.tree.selection()
            selected = selected[0] if selected else None
            self.tree.delete(*self.tree.get_children())
            self.rows = {}
            shown = 0
            for product, own, linked in groups:
                if selected_category != ALL_CATEGORIES and product_category(product) != selected_category:
                    continue
                ozon_selection = ozon_selected.get(product.article)
                wb_selection = wb_selected.get(product.article)
                active_linked = list(ozon_selection.active) if show_ozon and ozon_selection else []
                hidden_linked_all = list(ozon_selection.hidden) if show_ozon and ozon_selection else []
                active_wb = list(wb_selection.active) if show_wb and wb_selection else []
                hidden_wb_all = list(wb_selection.hidden) if show_wb and wb_selection else []
                manual_ozon = ({str(c["product_id"]) for c in ozon_selection.manually_included}
                               if show_ozon and ozon_selection else set())
                manual_wb = ({str(c["nm_id"]) for c in wb_selection.manually_included}
                             if show_wb and wb_selection else set())
                primary = own[0] if own else None
                cheaper = cheaper_competitor_cards(primary, active_linked) if show_ozon else []
                own_text = f"{product.article} · {product.name}"
                own_search = [own_text, product.category]
                for own_card in own if show_ozon else []:
                    own_search.extend((own_card["url"], own_card["product_id"], own_card["name"]))
                own_match = not query or query in " ".join(str(v or "") for v in own_search).casefold()
                cards_match = active_linked if own_match else [c for c in active_linked if query in " ".join(
                    str(c[k] or "") for k in ("name", "url", "product_id", "check_message")
                ).casefold()]
                wb_match = active_wb if own_match else [c for c in active_wb if query in " ".join(
                    str(c[k] or "") for k in ("name", "url", "nm_id")
                ).casefold()]
                hidden_linked = hidden_linked_all if own_match else [c for c in hidden_linked_all if query in " ".join(
                    str(c[k] or "") for k in ("name", "url", "product_id", "check_message")
                ).casefold()]
                hidden_wb = hidden_wb_all if own_match else [c for c in hidden_wb_all if query in " ".join(
                    str(c[k] or "") for k in ("name", "url", "nm_id")
                ).casefold()]
                if query and not own_match and not cards_match and not wb_match and not hidden_linked and not hidden_wb:
                    continue
                shown += 1
                pid = f"own:{product.article}"
                displayed_own = primary if show_ozon else None
                if displayed_own:
                    own_qty = primary["pack_qty"] or 1
                    own_values = (
                        money(primary["card_kopecks"]), money(primary["regular_kopecks"]),
                        money(primary["card_kopecks"], own_qty) if primary["card_kopecks"] else "—",
                        money(primary["regular_kopecks"], own_qty) if primary["regular_kopecks"] else "—",
                    )
                    own_checked = stamp(primary["checked_at"])
                else:
                    own_values = ("—", "—", "—", "—")
                    own_checked = ""
                self.tree.insert("", "end", iid=pid, text=own_text,
                                 values=(product.article, product.category, "Наш товар",
                                         ((f"WB-конкурентов: {len(active_wb)}" +
                                           (f" · скрыто наборов: {len(hidden_wb_all)}" if hidden_wb_all else ""))
                                          if platform == PLATFORM_WB else
                                          own_price_status(primary, len(active_linked) + len(active_wb),
                                                           len(hidden_linked_all) + len(hidden_wb_all))),
                                         "",
                                         displayed_own["product_id"] if displayed_own else "",
                                         displayed_own["pack_qty"] or "—" if displayed_own else "",
                                         displayed_own["url"] if displayed_own else "",
                                         *own_values, own_checked),
                                 open=True, tags=("own", "own_cheaper") if cheaper else ("own",))
                self.rows[pid] = {
                    "kind": "own", "article": product.article, "own_card": primary,
                    "url": displayed_own["url"] if displayed_own else "",
                    "cheaper": cheaper,
                }
                if not active_linked and not active_wb:
                    cid = f"missing:{product.article}"
                    self.tree.insert(pid, "end", iid=cid, text="— аналогов в списке конкурентов нет —",
                                     values=(product.article, product.category, "Нет конкурентов", "",
                                             "", "", "", "", "", "", "", ""))
                    self.rows[cid] = {"kind": "missing", "article": product.article}
                # При нескольких наших карточках первая показана прямо в строке
                # нашего товара, каждая дополнительная — отдельной строкой.
                for card in own[1:] if show_ozon else []:
                    cid = f"card:{product.article}:{card['product_id']}"
                    qty = card["pack_qty"] or 1
                    self.tree.insert(
                        pid, "end", iid=cid, text=card["name"] or f"Наш товар {card['product_id']}",
                        values=(product.article, product.category, "Наш товар", check_status_text(card),
                                "",
                                card["product_id"], card["pack_qty"] or "—", card["url"] or "",
                                money(card["card_kopecks"]), money(card["regular_kopecks"]),
                                money(card["card_kopecks"], qty) if card["card_kopecks"] else "—",
                                money(card["regular_kopecks"], qty) if card["regular_kopecks"] else "—",
                                stamp(card["checked_at"])),
                    )
                    self.rows[cid] = {"kind": "card", "article": product.article, "card": card, "url": card["url"]}
                for card in cards_match:
                    cid = f"card:{product.article}:{card['product_id']}"
                    qty = card["pack_qty"] or 1
                    manual = str(card["product_id"]) in manual_ozon
                    self.tree.insert(
                        pid, "end", iid=cid,
                        text=card["name"] or f"Ozon {card['product_id']}",
                        values=(product.article, product.category, "Конкурент",
                                check_status_text(card) + (" · в отчёт вручную" if manual else ""), "☑",
                                card["product_id"], card["pack_qty"] or "—", card["url"] or "",
                                money(card["card_kopecks"]), money(card["regular_kopecks"]),
                                money(card["card_kopecks"], qty) if card["card_kopecks"] else "—",
                                money(card["regular_kopecks"], qty) if card["regular_kopecks"] else "—",
                                stamp(card["checked_at"])),
                        tags=("manual_report",) if manual else (),
                    )
                    self.rows[cid] = {"kind": "card", "article": product.article, "card": card, "url": card["url"],
                                      "report_toggle": ("ozon", product.article, card["product_id"], True) if manual else None}
                for card in wb_match:
                    cid = f"wb:{product.article}:{card['nm_id']}"
                    observation = wb_latest.get(str(card["nm_id"]))
                    current = wb.price_is_current(observation)
                    unavailable = wb.is_out_of_stock(observation)
                    stale = observation is not None and not current
                    qty = int(card["pack_qty"] or 1)
                    wallet = observation["price_kopecks"] if current else None
                    ordinary = observation["regular_kopecks"] if current else None
                    checked = stamp(observation["checked_at"]) if observation else "—"
                    if unavailable:
                        checked = stamp(observation["unavailable_at"])
                    elif stale:
                        checked += " · устарела"
                    if unavailable:
                        check_status = "Нет в наличии (Москва)"
                    elif current:
                        check_status = "WB Кошелёк подтверждён"
                    else:
                        check_status = "Цена WB устарела" if stale else "Проверить цену WB"
                    manual = str(card["nm_id"]) in manual_wb
                    self.tree.insert(
                        pid, "end", iid=cid, text=card["name"] or f"WB {card['nm_id']}",
                        values=(product.article, product.category, "WB",
                                check_status + (" · в отчёт вручную" if manual else ""), "☑",
                                card["nm_id"], qty, card["url"],
                                money(wallet), money(ordinary), money(wallet, qty), money(ordinary, qty), checked),
                        tags=("manual_report",) if manual else (),
                    )
                    self.rows[cid] = {"kind": "wb", "article": product.article, "card": card, "url": card["url"],
                                      "report_toggle": ("wb", product.article, card["nm_id"], True) if manual else None}

                # Автоматически скрытые наборы не удаляются: они лежат в
                # свёрнутой группе под нашим товаром и имеют галочку «В отчёт».
                if hidden_linked:
                    gid = f"hidden:ozon:{product.article}"
                    self.tree.insert(pid, "end", iid=gid, text=f"Ozon · скрытые наборы — {len(hidden_linked_all)}",
                                     values=(product.article, product.category, "Скрытые",
                                             "Есть одиночный конкурент с действующей ценой", "", "", "", "", "", "", "", "", ""),
                                     open=bool(query and not own_match), tags=("hidden_group",))
                    self.rows[gid] = {"kind": "hidden_group", "article": product.article, "platform": "ozon"}
                    for card in hidden_linked:
                        cid = f"card:{product.article}:{card['product_id']}"
                        qty = card["pack_qty"] or 1
                        self.tree.insert(gid, "end", iid=cid, text=card["name"] or f"Ozon {card['product_id']}",
                                         values=(product.article, product.category, "Конкурент",
                                                 "Скрыт правилом: есть одиночный конкурент с действующей ценой", "☐",
                                                 card["product_id"], card["pack_qty"] or "—", card["url"] or "",
                                                 money(card["card_kopecks"]), money(card["regular_kopecks"]),
                                                 money(card["card_kopecks"], qty) if card["card_kopecks"] else "—",
                                                 money(card["regular_kopecks"], qty) if card["regular_kopecks"] else "—",
                                                 stamp(card["checked_at"])), tags=("hidden_card",))
                        self.rows[cid] = {"kind": "card", "article": product.article, "card": card, "url": card["url"],
                                          "report_toggle": ("ozon", product.article, card["product_id"], False)}
                if hidden_wb:
                    gid = f"hidden:wb:{product.article}"
                    self.tree.insert(pid, "end", iid=gid, text=f"WB · скрытые наборы — {len(hidden_wb_all)}",
                                     values=(product.article, product.category, "Скрытые",
                                             "Есть одиночный конкурент WB с действующей ценой", "", "", "", "", "", "", "", "", ""),
                                     open=bool(query and not own_match), tags=("hidden_group",))
                    self.rows[gid] = {"kind": "hidden_group", "article": product.article, "platform": "wb"}
                    for card in hidden_wb:
                        cid = f"wb:{product.article}:{card['nm_id']}"
                        observation = wb_latest.get(str(card["nm_id"]))
                        current = wb.price_is_current(observation)
                        unavailable = wb.is_out_of_stock(observation)
                        stale = observation is not None and not current
                        qty = int(card["pack_qty"] or 1)
                        wallet = observation["price_kopecks"] if current else None
                        ordinary = observation["regular_kopecks"] if current else None
                        checked = stamp(observation["checked_at"]) if observation else "—"
                        if unavailable:
                            checked = stamp(observation["unavailable_at"])
                        elif stale:
                            checked += " · устарела"
                        status = ("Скрыт правилом: есть одиночный конкурент WB с действующей ценой"
                                  + (" · цена устарела" if stale else "") + (" · нет в наличии" if unavailable else ""))
                        self.tree.insert(gid, "end", iid=cid, text=card["name"] or f"WB {card['nm_id']}",
                                         values=(product.article, product.category, "WB", status, "☐",
                                                 card["nm_id"], qty, card["url"],
                                                 money(wallet), money(ordinary), money(wallet, qty), money(ordinary, qty), checked),
                                         tags=("hidden_card",))
                        self.rows[cid] = {"kind": "wb", "article": product.article, "card": card, "url": card["url"],
                                          "report_toggle": ("wb", product.article, card["nm_id"], False)}
            self._shown_count = shown
            if not shown:
                cid = "empty:filter"
                self.tree.insert(
                    "", "end", iid=cid,
                    text="Ничего не найдено. Измените фильтр.",
                    values=("",) * len(COMPETITOR_COLUMN_SPECS), tags=("empty",),
                )
                self.rows[cid] = {"kind": "empty"}
            if selected and self.tree.exists(selected):
                self.tree.selection_set(selected)
            for iid in old_open & set(self.rows):
                self.tree.item(iid, open=True)
            self._sync_actions()
            self._update_status(groups, wb_links)
        except Exception:
            self.status.set("Не удалось прочитать список конкурентов из хранилища ОА.")

    def _update_status(self, groups, wb_links=()):
        job = prices.latest_job(self.app.db)
        job_text = ""
        if job:
            states = {
                "pending": "ожидает запуска расширения в Chrome",
                "running": "расширение проверяет карточки",
                "done": "проверка завершена",
                "partial": "проверка неполная",
                "failed": "проверка не выполнена",
                "cancelled": "остановлено пользователем",
            }
            job_text = (f" · Последняя проверка: {states.get(job['state'], job['state'])} "
                        f"{stamp(job['updated'])} {job['message']}").rstrip()
        stage = getattr(self, "_wb_progress", None)
        access_retry = self.app.db.get_setting(prices.RETRY_JOB, "")
        if access_retry:
            with self.app.db.read() as con:
                until = prices.access_pause_until(con, datetime.now().timestamp())
            job_text = " · Проверка доступа к Ozon " + (stamp(until) if until else "ожидает запуска")
        if self._stop_requested:
            job_text = " · Останавливаем проверку цен. Закрываем служебный Chrome."
        elif stage:
            job_text = (f" · Фоновая проверка WB: {stage.get('saved', 0)} из {stage.get('total', 0)} цен."
                        if stage["state"] == "running" else " · Подготовка проверки WB.")
        own_cards = sum(len(own) for _product, own, _linked in groups)
        own_priced = sum(bool(own) and own[0]["checked_at"] is not None
                         for _product, own, _linked in groups)
        self.status.set(
            (job_text.lstrip(" ·") + " · " if stage or access_retry or self._stop_requested else "") +
            f"Показано товаров: {self._shown_count} из {len(groups)} · "
            f"Обновлено из ОА в {datetime.now().strftime('%H:%M:%S')} · Активных наших товаров: "
            f"{len(groups)} · Наших карточек: {own_cards} · Наша цена подтверждена: {own_priced} · "
            f"Карточек конкурентов: {sum(len(linked) for _, _own, linked in groups)} · "
            f"Без привязанных конкурентов Ozon: {sum(not linked for _, _own, linked in groups)}" +
            f" · WB-ссылок: {len(wb_links)}" + ("" if stage or access_retry or self._stop_requested else job_text) +
            (" · " + self.wb_tab.check_status.get() if self.wb_tab is not None and self.wb_tab.check_status.get() else "")
        )

    def check_now(self):
        """Start the same extension check as «Проверить сейчас» in Monitoring."""
        from .competitor_checks import ozon_enabled, wb_enabled
        if self._selected_wb() is not None:
            if not wb_enabled(self.app.db):
                messagebox.showinfo("Проверка цен", "Проверка конкурентов WB отключена в настройках.", parent=self)
                return
            self.wb_check_selected()
            return
        if self.platform.get() == PLATFORM_WB:
            if not wb_enabled(self.app.db):
                messagebox.showinfo("Проверка цен", "Проверка конкурентов WB отключена в настройках.", parent=self)
                return
            self.wb_check_all()
            return
        if not ozon_enabled(self.app.db):
            if self.platform.get() == ALL_PLATFORMS and wb_enabled(self.app.db):
                self.wb_check_all()
            else:
                messagebox.showinfo("Проверка цен", "Проверка конкурентов Ozon отключена в настройках.", parent=self)
            return
        self.app.browser_prices_tab.request()
        self.refresh(force=True)

    def _open_dialog(self, record, role="competitor"):
        try:
            if self._dialog is not None and self._dialog.winfo_exists():
                self._dialog.lift()
                self._dialog.focus_set()
                return
        except tk.TclError:
            pass
        row = self._selected()
        if (row is None or (record is None and row.get("kind") != "own")
                or (record is not None and row.get("kind") not in ("card", "own"))):
            return
        article = record["article"] if record is not None else row["article"]
        product = next((p for p in self.app.db.list_products(active_only=True) if p.article == article), None)
        if product is None:
            messagebox.showinfo("Цены конкурентов", "Выбранный товар больше не активен в справочнике.", parent=self)
            return
        dialog = CompetitorCardDialog(
            self, self.app.db, article, product.name, record, self._card_saved, role=role,
        )
        dialog.bind("<Destroy>", self._dialog_destroyed, add="+")
        self._dialog = dialog

    def _dialog_destroyed(self, event):
        if event.widget is self._dialog:
            self._dialog = None

    def add_competitor(self):
        row = self._selected()
        if row is None or row.get("kind") != "own":
            messagebox.showinfo("Цены конкурентов", "Сначала выберите строку нашего товара из списка.", parent=self)
            return
        self._open_dialog(None, "competitor")

    def add_own_card(self):
        row = self._selected()
        if row is None or row.get("kind") != "own":
            messagebox.showinfo("Цены конкурентов", "Сначала выберите строку нашего товара из списка.", parent=self)
            return
        self._open_dialog(None, "own")

    def edit_competitor(self):
        if self._selected_wb() is not None and self.wb_tab is not None:
            self.wb_tab.edit()
            return
        record = self._selected_card()
        if record is None:
            messagebox.showinfo("Цены конкурентов", "Выберите строку карточки, которую нужно изменить.", parent=self)
            return
        self._open_dialog(record)

    def delete_competitor(self):
        if self._selected_wb() is not None and self.wb_tab is not None:
            self.wb_tab.delete()
            return
        record = self._selected_card()
        if record is None:
            messagebox.showinfo("Цены конкурентов", "Выберите строку карточки, которую нужно удалить.", parent=self)
            return
        name = record["name"] or f"Ozon {record['product_id']}"
        own = record["role"] == "own"
        if not messagebox.askyesno(
            "Удалить нашу карточку" if own else "Удалить конкурента",
            f"Удалить {'нашу карточку' if own else 'конкурента'} «{name}» у товара {record['article']}?\n\n"
            "Ссылка перестанет участвовать в будущих проверках. Уже собранная история цен сохранится.",
            parent=self,
        ):
            return
        prices.delete_card(self.app.db, record["article"], record["product_id"])
        self.refresh(force=True)

    def _card_saved(self, result):
        if result.get("platform") == "wb":
            self.refresh(force=True)
            iid = f"wb:{result['article']}:{result['product_id']}"
            if not self.tree.exists(iid) and self.tree.exists(f"own:{result['article']}"):
                iid = f"own:{result['article']}"
            if self.tree.exists(iid):
                self.tree.selection_set(iid)
                self.tree.see(iid)
            self._sync_actions()
            # Раньше WB-ветка молча игнорировала «Добавить и проверить»:
            # карточка сохранялась, но ни потока, ни события проверки не было.
            if result.get("start_check") and self.wb_tab is not None:
                self.wb_tab.check_selected()
            return
        if result.get("start_check"):
            self.app.browser_prices_tab.request(product_ids={result["product_id"]})
        self.refresh(force=True)
        iid = f"card:{result['article']}:{result['product_id']}"
        if not self.tree.exists(iid) and self.tree.exists(f"own:{result['article']}"):
            iid = f"own:{result['article']}"
        if self.tree.exists(iid):
            self.tree.selection_set(iid)
            self.tree.see(iid)
        self._sync_actions()

    def _open_url(self, url, *, kind="ozon"):
        if not url:
            return False
        try:
            if kind == "wb":
                open_wb_card_in_chrome(url)
            else:
                open_in_chrome(url)
        except ChromeLinkError as exc:
            messagebox.showerror("Открыть ссылку в Chrome", str(exc), parent=self)
            return False
        return True

    def open_selected(self):
        wb_row = self._selected_wb()
        if wb_row is not None:
            self._open_url(wb_row["url"], kind="wb")
            return
        record = self._selected_card()
        if record:
            self._open_url(record["url"])

    def wb_show_history(self):
        if self.wb_tab is not None:
            self.wb_tab.show_history()

    def wb_check_selected(self):
        if self.wb_tab is not None:
            self.wb_tab.check_selected()

    def wb_check_all(self):
        if self.wb_tab is not None:
            self.wb_tab.check_all()

    def wb_cancel(self):
        if self.wb_tab is not None:
            self.wb_tab.cancel_check()

    def ozon_show_history(self):
        record = self._selected_card() if self._selected() and self._selected().get("kind") == "card" else None
        if record is None:
            messagebox.showinfo("История цен Ozon", "Сначала выберите строку конкурента Ozon.", parent=self)
            return
        win = tk.Toplevel(self)
        win.title(f"История цен Ozon · {record['name'] or record['product_id']}")
        win.geometry("720x420")
        ttk.Label(win, text="Подтверждённые цены публичной карточки Ozon (Москва).", style="Muted.TLabel").pack(anchor="w", padx=6, pady=5)
        columns = ("checked", "card", "regular", "title")
        tree = ttk.Treeview(win, columns=columns, show="headings")
        for col, title, width in zip(columns, ("Проверено", "С банками", "Другие банки", "Название при проверке"), (140, 100, 110, 340)):
            tree.heading(col, text=title); tree.column(col, width=width, stretch=col == "title")
        for obs in prices.history(self.app.db, record["product_id"]):
            tree.insert("", "end", values=(stamp(obs["checked_at"]), money(obs["card_kopecks"]), money(obs["regular_kopecks"]), obs["title"] or "—"))
        scroll = ttk.Scrollbar(win, command=tree.yview); tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y"); tree.pack(side="left", fill="both", expand=True)

    def ozon_check_selected(self):
        record = self._selected_card() if self._selected() and self._selected().get("kind") == "card" else None
        if record is None:
            messagebox.showinfo("Цены Ozon", "Сначала выберите строку конкурента Ozon.", parent=self)
            return
        selected = self.tree.selection()
        toggle = self.rows.get(selected[0], {}).get("report_toggle") if selected else None
        if toggle and not toggle[3] and not competitor_checks.hidden_prices_enabled(self.app.db):
            messagebox.showinfo(
                "Цены Ozon",
                "Скрытые наборы не собираются. Включите «Получать цены скрытых конкурентов» в настройках.",
                parent=self,
            )
            return
        if not competitor_checks.ozon_enabled(self.app.db):
            messagebox.showinfo("Цены Ozon", "Проверка конкурентов Ozon отключена в настройках.", parent=self)
            return
        self.app.browser_prices_tab.request(product_ids={str(record["product_id"])})
        self.refresh(force=True)

    def ozon_check_all(self):
        if not competitor_checks.ozon_enabled(self.app.db):
            messagebox.showinfo("Цены Ozon", "Проверка конкурентов Ozon отключена в настройках.", parent=self)
            return
        self.app.browser_prices_tab.request()
        self.refresh(force=True)

    def stop_check(self):
        """Stop the competitor cycle in both foreground and background workers."""
        manual = self.wb_tab is not None and self.wb_tab._check_job is not None
        if manual:
            self.wb_tab.cancel_check()
        try:
            prices.request_stop(self.app.db)
        except Exception as exc:
            messagebox.showerror("Остановить проверку цен", f"Не удалось передать отмену: {exc}", parent=self)
            return
        self._stop_requested = True
        from .wb_auto import close_orphaned_ozon_chrome
        import threading
        if not manual:
            threading.Thread(target=close_orphaned_ozon_chrome, args=(self.app.db,),
                             name="competitor-stop-close", daemon=True).start()
        self.status.set("Останавливаем проверку конкурентов Ozon и WB. Закрываем служебный Chrome.")
        self.refresh(force=True)

    def _double_click(self, event):
        """Двойной щелчок по строке открывает ссылку, но не меняет раскрытие.

        Штатный ttk::treeview::DoubleClick переключает open у строки в любом
        месте, поэтому наш binding всегда возвращает "break". Индикатор
        (стрелку) обрабатывает только штатный одиночный Button-1: первый
        щелчок по ней раскрывает/сворачивает один раз, а второй щелчок серии
        не открывает ссылку и не переключает состояние повторно.
        """
        region = str(self.tree.identify_region(event.x, event.y) or "")
        element = str(self.tree.identify_element(event.x, event.y) or "").casefold()
        if region not in ("tree", "cell"):
            return "break"
        if "indicator" in element or "disclosure" in element:
            return "break"
        if region == "cell" and self.tree.identify_column(event.x) == self._report_column():
            return "break"
        iid = self.tree.identify_row(event.y)
        if iid:
            row = self.rows.get(iid, {})
            self._open_url(row.get("url", ""), kind=row.get("kind", "ozon"))
        return "break"

    def _report_column(self):
        return f"#{next(i for i, spec in enumerate(COMPETITOR_COLUMN_SPECS, 1) if spec[0] == 'report')}"

    def _toggle_report(self, iid):
        """Переключить ручное включение автоматически скрытого набора."""
        row = self.rows.get(iid, {})
        toggle = row.get("report_toggle")
        if not toggle:
            return False
        platform, article, card_id, included = toggle
        try:
            visibility.set_manual_included(self.app.db, platform, article, card_id, not included)
        except Exception as exc:
            messagebox.showerror("Цены конкурентов", f"Не удалось сохранить выбор для отчёта: {exc}", parent=self)
            return False
        self.refresh(force=True)
        # Галочка меняет не только видимый список, но и минимальные цены,
        # которые уже могли быть рассчитаны в зависимых вкладках.
        ladder = getattr(self.app, "price_ladder_tab", None)
        if ladder is not None:
            ladder.refresh(stamp=False)
        optimal = getattr(self.app, "optimal_price_tab", None)
        if optimal is not None:
            optimal.refresh()
        if self.tree.exists(iid):
            self.tree.selection_set(iid)
            self.tree.see(iid)
            self._sync_actions()
        return True

    def _on_report_click(self, event):
        region = str(self.tree.identify_region(event.x, event.y) or "")
        if region == "cell" and self.tree.identify_column(event.x) == self._report_column():
            iid = self.tree.identify_row(event.y)
            if iid and self.rows.get(iid, {}).get("report_toggle"):
                self._toggle_report(iid)
                return "break"
        return None

    def _on_report_key(self, _event=None):
        selected = self.tree.selection()
        if selected and self.rows.get(selected[0], {}).get("report_toggle"):
            self._toggle_report(selected[0])
            return "break"
        return None

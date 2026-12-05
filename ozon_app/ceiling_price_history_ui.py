from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from .price_monitor_storage import latest_prices, price_events
from .price_monitor_ui import _local_time
from .seller_prices import SELLER_PRICE, SITE_PRICE
from .ui import _date_display, _money, _parse_number, _plain_number


_REPORT = "Из отчётов"
_CURRENT = "Текущие на Ozon"
_CHANGES = "Изменения на Ozon"
_REPORT_COLUMNS = ("article", "name", "period", "run", "price", "source")
_CURRENT_COLUMNS = ("article", "name", "price", "seller_checked", "site", "site_checked")
_CHANGE_COLUMNS = ("observed", "article", "name", "source", "before", "after")


class CeilingPriceHistoryTab(ttk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, padding=8)
        self.app = app
        self.records = {}
        self.rows = []
        self.monitor = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        self.mode = tk.StringVar(master=self, value=_REPORT)
        self.monitor_controls = ttk.Frame(self)
        self.monitor_controls.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        mode_box = ttk.Combobox(
            self.monitor_controls, textvariable=self.mode, state="readonly", width=23,
            values=(_REPORT, _CURRENT, _CHANGES),
        )
        mode_box.pack(side="left", padx=(0, 8))
        mode_box.bind("<<ComboboxSelected>>", self._change_view)
        self.connect_button = ttk.Button(self.monitor_controls, text="Подключить Ozon…", command=self._open_connection)
        self.connect_button.pack(side="left", padx=(0, 8))
        self.sync_button = ttk.Button(self.monitor_controls, text="Обновить цены Ozon", command=self._sync)
        self.sync_button.pack(side="left", padx=(0, 8))
        self.journal_button = ttk.Button(
            self.monitor_controls, text="Изменения по товару", state="disabled", command=self._open_item_changes,
        )
        self.journal_button.pack(side="left")
        self.monitor_controls.grid_remove()

        controls = ttk.Frame(self)
        controls.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(controls, text="Артикул или название").pack(side="left", padx=(0, 6))
        self.search = tk.StringVar(master=self)
        ttk.Entry(controls, textvariable=self.search, width=25).pack(side="left", padx=(0, 10))
        self.missing_only = tk.BooleanVar(master=self, value=False)
        self.missing_button = ttk.Checkbutton(
            controls, text="Без цены", variable=self.missing_only, command=self._populate,
        )
        self.missing_button.pack(side="left", padx=(0, 10))
        self.show_archived = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(
            controls, text="Показывать архивные товары", variable=self.show_archived, command=self.refresh,
        ).pack(side="left", padx=(0, 10))
        self.edit_button = ttk.Button(controls, text="Изменить цену…", command=self._edit, state="disabled")
        self.edit_button.pack(side="left")
        self.tree = app._create_tree(
            self,
            list(_REPORT_COLUMNS) + ["seller_checked", "site", "site_checked", "observed", "before", "after"],
            ["Артикул", "Наименование", "Период", "№ отчёта", "Предельная цена", "Источник",
             "Проверена цена продавца", "Цена на сайте", "Проверена цена сайта", "Обнаружено", "Было, ₽", "Стало, ₽"],
            row=2, widths=[120, 225, 185, 82, 135, 135, 160, 125, 155, 150, 110, 110],
        )
        self.tree.configure(selectmode="browse", displaycolumns=_REPORT_COLUMNS)
        self.tree.bind("<<TreeviewSelect>>", self._update_buttons)
        self.tree.bind("<Double-1>", self._activate_row)
        self.help = tk.StringVar(master=self, value="В этом виде можно изменить цену товара за период отчёта.")
        ttk.Label(self, textvariable=self.help, style="Muted.TLabel", wraplength=1050).grid(
            row=3, column=0, sticky="w", pady=(5, 0),
        )
        self.search.trace_add("write", lambda *_args: self._populate())

    def attach_monitor(self, monitor) -> None:
        self.monitor = monitor
        self.monitor_controls.grid()
        ttk.Label(self, textvariable=monitor.status, wraplength=1050).grid(
            row=4, column=0, sticky="w", pady=(3, 0),
        )
        self._update_monitor_controls()

    def open(self, article: str, run_id: int | None) -> None:
        self.mode.set(_REPORT)
        self.missing_only.set(False)
        self.search.set(article)
        self.refresh()
        if article and run_id is not None:
            self._select(f"{run_id}/{article}")

    def refresh(self) -> None:
        self.rows = (
            self.app.db.ceiling_price_history(show_archived=self.show_archived.get())
            if self.mode.get() == _REPORT else []
        )
        self._populate()
        self._update_monitor_controls()

    def _change_view(self, _event=None) -> None:
        self.refresh()

    def _open_connection(self) -> None:
        if self.monitor:
            self.mode.set(_CURRENT)
            self.refresh()
            self.monitor.open()

    def _sync(self) -> None:
        if self.monitor:
            self.mode.set(_CURRENT)
            self.refresh()
            self.monitor.refresh()

    def _update_monitor_controls(self) -> None:
        if not self.monitor:
            return
        connected = self.monitor.credentials is not None
        self.connect_button.configure(text="Настроить Ozon…" if connected else "Подключить Ozon…")
        self.sync_button.configure(state="normal" if connected and not self.monitor.pending else "disabled")

    def _open_item_changes(self) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        article = self.tree.set(selection[0], "article")
        self.mode.set(_CHANGES)
        self.search.set(article)
        self.refresh()

    def _populate(self) -> None:
        query = self.search.get().strip().casefold()
        selection = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self.records.clear()
        mode = self.mode.get()
        self.missing_button.configure(state="normal" if mode == _REPORT else "disabled")
        self.tree.heading("price", text="Цена продавца" if mode == _CURRENT else "Предельная цена")
        if mode == _REPORT:
            self.tree.configure(displaycolumns=_REPORT_COLUMNS)
            self.help.set("В этом виде можно изменить цену товара за период отчёта.")
            self._populate_report(query)
        else:
            self.tree.configure(displaycolumns=_CURRENT_COLUMNS if mode == _CURRENT else _CHANGE_COLUMNS)
            self.help.set(
                "Цена на сайте берётся из отчёта Ozon без выбора региона. Время указано по часам компьютера."
                if mode == _CURRENT else
                "Показано до 500 записей. Пустое «Было» означает первое наблюдение."
            )
            self._populate_monitor(query, mode)
        if selection:
            self._select(selection[0])
        self._update_buttons()

    def _populate_report(self, query: str) -> None:
        for record in self.rows:
            article, name, run_id = record["article"], record["name"], record["run_id"]
            if query and query not in article.casefold() and query not in name.casefold():
                continue
            automatic, manual = record["automatic_price"], record["manual_price"]
            price = manual if manual is not None else automatic
            if self.missing_only.get() and price is not None:
                continue
            source = "Вручную" if manual is not None else ("Из начислений" if automatic is not None else "Укажите цену")
            period = f"{_date_display(record['period_start'])} – {_date_display(record['period_end'])}"
            item = f"{run_id}/{article}"
            self.records[item] = record
            self.tree.insert(
                "", "end", iid=item, values=(article, name, period, self.app._run_number(run_id), _money(price), source),
            )

    def _populate_monitor(self, query: str, mode: str) -> None:
        account = self.monitor.account_id if self.monitor else None
        if not account:
            return
        db = self.app.db
        catalog = db.product_map()
        rows = latest_prices(db, account)
        matching = {}
        for row in rows:
            article = row["article"]
            product = catalog.get(article)
            if product is not None and not product.active and not self.show_archived.get():
                continue
            name = product.name if product is not None else ""
            if query in article.casefold() or query in name.casefold():
                matching.setdefault(article, (name, {}))[1][row["kind"]] = row

        if mode == _CURRENT:
            for article, (name, prices) in matching.items():
                values = {"article": article, "name": name}
                for kind, column, checked in ((SELLER_PRICE, "price", "seller_checked"), (SITE_PRICE, "site", "site_checked")):
                    record = prices.get(kind)
                    values[column] = "—" if record is None else _money(record["price_kopecks"] / 100)
                    values[checked] = "—" if record is None else _local_time(record["confirmed_at"])
                self._insert(f"ozon:{article}", values)
        else:
            article = next((item for item in matching if item.casefold() == query), "")
            for event in price_events(db, account, article):
                article = event["article"]
                if article not in matching:
                    continue
                before = event["previous_kopecks"]
                self._insert(f"change:{event['id']}", {
                    "observed": _local_time(event["observed_at"]), "article": article, "name": matching[article][0],
                    "source": "Продавец" if event["kind"] == SELLER_PRICE else "Сайт Ozon",
                    "before": "—" if before is None else _money(before / 100),
                    "after": _money(event["price_kopecks"] / 100),
                })

    def _insert(self, iid: str, values: dict[str, str]) -> None:
        self.tree.insert("", "end", iid=iid, values=[values.get(key, "") for key in self.tree["columns"]])

    def _select(self, item: str) -> None:
        if self.tree.exists(item):
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)

    def _update_buttons(self, _event=None) -> None:
        selection = self.tree.selection()
        editable = self.mode.get() == _REPORT and bool(selection) and selection[0] in self.records
        self.edit_button.configure(state="normal" if editable else "disabled")
        journal = self.mode.get() != _CHANGES and bool(selection)
        self.journal_button.configure(state="normal" if journal else "disabled")

    def _activate_row(self, event) -> None:
        item = self.tree.identify_row(event.y)
        if item and self.tree.identify_region(event.x, event.y) == "cell":
            self._select(item)
            if self.mode.get() == _REPORT:
                self._edit()
            elif self.mode.get() == _CURRENT:
                self._open_item_changes()

    def _edit(self) -> None:
        selection = self.tree.selection()
        record = self.records.get(selection[0]) if selection else None
        if record is None:
            return
        article, run_id = record["article"], record["run_id"]
        current = record["manual_price"] if record["manual_price"] is not None else record["automatic_price"]
        period = self.tree.set(selection[0], "period")
        raw_value = simpledialog.askstring(
            "Предельная цена", f"{article} · {period}\nВведите цену за штуку в рублях.",
            initialvalue=_plain_number(current), parent=self,
        )
        if raw_value is None:
            return
        try:
            price = _parse_number(raw_value)
        except ValueError:
            messagebox.showerror("Предельная цена", "Введите положительную цену за штуку.", parent=self)
            return
        try:
            self.app.db.save_manual_ceiling_price(run_id, article, price)
        except ValueError as exc:
            messagebox.showerror("Предельная цена", str(exc), parent=self)
            return
        self.app.refresh_runs()

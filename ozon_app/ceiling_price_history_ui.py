from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from .ui import _date_display, _money, _parse_number, _plain_number


class CeilingPriceHistoryTab(ttk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, padding=8)
        self.app = app
        self.records = {}
        self.rows = []
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        ttk.Label(
            self,
            text="Выберите строку, чтобы ввести или изменить цену за период.",
            style="Muted.TLabel",
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))
        controls = ttk.Frame(self)
        controls.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(controls, text="Артикул или название").pack(side="left", padx=(0, 6))
        self.search = tk.StringVar(master=self)
        ttk.Entry(controls, textvariable=self.search, width=25).pack(side="left", padx=(0, 10))
        self.missing_only = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(
            controls, text="Без цены", variable=self.missing_only, command=self._populate,
        ).pack(side="left", padx=(0, 10))
        self.show_archived = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(
            controls, text="Показывать архивные товары", variable=self.show_archived, command=self.refresh,
        ).pack(side="left", padx=(0, 10))
        self.edit_button = ttk.Button(controls, text="Изменить цену…", command=self._edit, state="disabled")
        self.edit_button.pack(side="left")
        self.tree = app._create_tree(
            self, ["article", "name", "period", "run", "price", "source"],
            ["Артикул", "Наименование", "Период", "№ отчёта", "Предельная цена", "Источник"],
            row=2, widths=[120, 250, 210, 82, 145, 170],
        )
        self.tree.configure(selectmode="browse")
        self.tree.bind("<<TreeviewSelect>>", self._update_button)
        self.tree.bind("<Double-1>", self._edit_row)
        self.search.trace_add("write", lambda *_args: self._populate())

    def open(self, article: str, run_id: int | None) -> None:
        self.missing_only.set(False)
        self.search.set(article)
        self.refresh()
        if article and run_id is not None:
            self._select(f"{run_id}/{article}")

    def refresh(self) -> None:
        self.rows = self.app.db.ceiling_price_history(show_archived=self.show_archived.get())
        self._populate()

    def _populate(self) -> None:
        query = self.search.get().strip().casefold()
        selection = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self.records.clear()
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
        if selection:
            self._select(selection[0])
        self._update_button()

    def _select(self, item: str) -> None:
        if self.tree.exists(item):
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)

    def _update_button(self, _event=None) -> None:
        selection = self.tree.selection()
        editable = bool(selection) and selection[0] in self.records
        self.edit_button.configure(state="normal" if editable else "disabled")

    def _edit_row(self, event) -> None:
        item = self.tree.identify_row(event.y)
        if item and self.tree.identify_region(event.x, event.y) == "cell":
            self._select(item)
            self._edit()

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

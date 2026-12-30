from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from .ceiling_price_timeline import ozon_price_timeline, report_price_end
from .price_monitor_storage import timeline_observations
from .ui import _date_display, _money, _parse_number, _plain_number


_COLUMNS = ("article", "name", "period", "price", "site", "source", "run", "seller_checked", "site_checked")
_HELP = ("До первой цены продавца из Ozon — цена из отчёта или введённая вручную. Дальше — история проверок Ozon; "
         "время проверки цен указано отдельно. Если отчёт пересекает дату перехода, его цена применяется к части до перехода. "
         "Цена на сайте указана без выбора региона.")


def _period(first: str, last: str) -> str:
    return _date_display(first) if first == last else f"{_date_display(first)} – {_date_display(last)}"


class CeilingPriceHistoryTab(ttk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, padding=8)
        self.app = app
        self.records = {}
        self.entries = []
        self.monitor = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        controls = ttk.Frame(self)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 8))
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
        self.edit_button.pack(side="left", padx=(0, 8))
        self.period_only = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(controls, text="ПЦ за отчёты", variable=self.period_only,
                        command=self.refresh).pack(side="left", padx=(0, 8))
        self.journal_button = ttk.Button(
            controls, text="История товара", state="disabled", command=self._filter_to_item,
        )
        self.journal_button.pack(side="left")
        self.tree = app._create_tree(
            self,
            list(_COLUMNS),
            ["Артикул", "Наименование", "Период / проверка", "Предельная цена", "Цена на сайте", "Источник",
             "№ отчёта", "Проверен продавец", "Проверен сайт"],
            row=1, widths=[105, 188, 171, 108, 100, 103, 78, 125, 125],
        )
        self.tree.configure(selectmode="browse")
        self.tree.bind("<<TreeviewSelect>>", self._update_buttons)
        self.tree.bind("<Double-1>", self._activate_row)
        self.detail = tk.StringVar(master=self, value=_HELP)
        ttk.Label(self, textvariable=self.detail, style="Muted.TLabel", wraplength=1030).grid(
            row=2, column=0, sticky="w", pady=(5, 0),
        )
        self.search.trace_add("write", lambda *_args: self._populate())

    def attach_monitor(self, monitor) -> None:
        self.monitor = monitor

    def open(self, article: str, run_id: int | None) -> None:
        self.missing_only.set(False)
        self.period_only.set(run_id is not None)
        self.search.set(article)
        self.refresh()
        if article:
            item = f"{run_id}/{article}"
            if not self.tree.exists(item):
                item = next((row for row in self.tree.get_children()
                             if self.tree.set(row, "article").casefold() == article.casefold()), "")
            if item:
                self._select(item)

    def refresh(self) -> None:
        db = self.app.db
        show_archived = self.show_archived.get()
        account = self.monitor.account_id if self.monitor else None
        cutoff, points = ozon_price_timeline(timeline_observations(db, account) if account else ())
        if self.period_only.get():
            cutoff, points = {}, ()
        catalog = {article.casefold(): product for article, product in db.product_map().items()}
        entries = []
        for record in db.ceiling_price_history(show_archived=show_archived):
            article, name, run_id = record["article"], record["name"], record["run_id"]
            first = record["period_start"]
            last = report_price_end(first, record["period_end"], cutoff.get(article.casefold()))
            if last is None:
                continue
            automatic, manual = record["automatic_price"], record["manual_price"]
            price = manual if manual is not None else automatic
            source = "Вручную" if manual is not None else ("Из начислений" if automatic is not None else "Укажите цену")
            note = record["ceiling_note"] if "ceiling_note" in record.keys() else ""
            if manual is None and automatic is not None and self.period_only.get() and note:
                if note.startswith(("Частично", "Оценка", "Отчёт · скидка")):
                    source = "Оценка"
                elif note.startswith(("ПЦ по истории", "Восстановлено")):
                    source = "Взвешенная"
            run_number = self.app._run_number(run_id)
            if record["report_status"] == "Неполный":
                run_number += " · Неполный"
            entries.append(((last, "", first, run_id), f"{run_id}/{article}", record, {
                "article": article, "name": name, "period": _period(first, last), "run": run_number,
                "price": _money(price), "site": "—", "source": source,
            }))
        for point in points:
            product = catalog.get(point.article.casefold())
            if product is not None and not product.active and not show_archived:
                continue
            article = product.article if product else point.article
            stamp = point.at.isoformat()
            values = {"article": article, "name": product.name if product else "", "run": "—", "source": "Ozon API",
                      "period": point.at.strftime("%d.%m.%Y %H:%M")}
            for check, price_key, date_key in ((point.seller, "price", "seller_checked"), (point.site, "site", "site_checked")):
                values[price_key] = _money(check.price / 100 if check else None)
                values[date_key] = check.checked_at.strftime("%d.%m.%Y %H:%M") if check else "—"
            entries.append(((stamp[:10], stamp, "", point.observation_id),
                            f"ozon:{point.observation_id}/{stamp}", None, values))
        entries.sort(key=lambda entry: entry[3]["article"].casefold())
        self.entries = sorted(entries, key=lambda entry: entry[0], reverse=True)
        self._update_buttons()
        self._populate()

    def _filter_to_item(self) -> None:
        selection = self.tree.selection()
        if selection:
            self.search.set(self.tree.set(selection[0], "article"))

    def _populate(self) -> None:
        query = self.search.get().strip().casefold()
        selection = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self.records.clear()
        for _, item, record, values in self.entries:
            if query not in values["article"].casefold() and query not in values["name"].casefold():
                continue
            if self.missing_only.get() and (record is None or values["source"] != "Укажите цену"):
                continue
            if record is not None:
                self.records[item] = record
            self._insert(item, values)
        if selection:
            self._select(selection[0])
        self._update_buttons()

    def _insert(self, iid: str, values: dict[str, str]) -> None:
        self.tree.insert("", "end", iid=iid, values=[values.get(key, "") for key in self.tree["columns"]])

    def _select(self, item: str) -> None:
        if self.tree.exists(item):
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)

    def _update_buttons(self, _event=None) -> None:
        selection = self.tree.selection()
        editable = bool(selection) and selection[0] in self.records
        detail = ("ПЦ до скидки за количество взвешена по продажам с учётом возвратов. "
                  "Знак ≈ означает оценку. Выберите строку для просмотра расчёта.") if self.period_only.get() else _HELP
        if editable and self.period_only.get():
            row = self.records[selection[0]]
            if row["manual_price"] is not None:
                detail = "Использована цена, указанная вручную для отчёта."
            elif "ceiling_breakdown" in row.keys() and row["ceiling_breakdown"]:
                detail = f"{row['ceiling_note']}. ПЦ до скидки × проданные штуки — {row['ceiling_breakdown']}."
        self.detail.set(detail)
        self.edit_button.configure(state="normal" if editable else "disabled")
        self.journal_button.configure(state="normal" if selection else "disabled")

    def _activate_row(self, event) -> None:
        item = self.tree.identify_row(event.y)
        if item and self.tree.identify_region(event.x, event.y) == "cell":
            self._select(item)
            if item in self.records:
                self._edit()
            else:
                self._filter_to_item()

    def _edit(self) -> None:
        selection = self.tree.selection()
        record = self.records.get(selection[0]) if selection else None
        if record is None:
            return
        article, run_id = record["article"], record["run_id"]
        current = record["manual_price"] if record["manual_price"] is not None else record["automatic_price"]
        period = _period(record["period_start"], record["period_end"])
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

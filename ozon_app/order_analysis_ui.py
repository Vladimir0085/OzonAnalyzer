"""Order-date view in Price Analysis; reading large archives never blocks Tk."""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from datetime import date
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .order_analysis import analyze_orders, group_orders
from .order_demand import order_account
from .order_files import SCHEMES, status_group
from .order_sync import import_orders, seed_legacy
from .seller_reports import account_folder, ozon_today

_DETAIL = [
    ("day", "Принят в обработку", 150), ("article", "Артикул", 115), ("sku", "SKU", 115),
    ("scheme", "Схема", 75), ("posting", "Отправление", 160), ("qty", "Шт.", 70),
    ("status", "Статус Ozon", 150), ("delivered", "Доставлен", 145), ("ops", "Даты операций", 160),
    ("seller", "Цена продавца, ₽/шт.", 165), ("source", "Источник цены продавца", 178),
    ("site", "Цена сайта до заказа, ₽/шт.", 185), ("paid", "Оплачено покупателем/шт.", 195),
    ("cash", "Начислено, ₽", 115), ("direct", "Остаток, ₽", 115), ("returns", "Возврат, шт.", 105),
    ("reason", "Сверка", 335)]
_SUMMARY = [
    ("day", "Дата заказа", 115), ("article", "Артикул", 115), ("sku", "SKU", 115),
    ("seller", "Цена продавца, ₽/шт.", 165), ("orders", "Заказов", 85), ("qty", "Заказано, шт.", 105),
    ("delivered", "Доставлено, шт.", 115), ("cancelled", "Отменено, шт.", 115), ("open", "В работе, шт.", 110),
    ("returns", "Возврат, шт.", 100), ("matched", "Сверено, шт.", 110), ("direct", "Остаток по группе, ₽", 160)]
_ALL = "Все месяцы"


def _rub(value):
    return "—" if value is None else f"{value:,.2f}".replace(",", " ").replace(".", ",")


def _at(text):
    return date.fromisoformat(text[:10]).strftime("%d.%m.%Y") + text[10:16] if text else "—"


class OrderAnalysisWindow(tk.Toplevel):
    def __init__(self, app, article=""):
        super().__init__(app)
        self.app, self.items, self.busy = app, [], False
        self.account = order_account(app.db, app.price_monitor.account_id)
        self.reload_pending = False
        self.title("Анализ цены · Заказы по дате заказа")
        self.geometry(f"{min(1270, self.winfo_screenwidth()-30)}x{min(670, self.winfo_screenheight()-100)}")
        self.minsize(650, 360)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self.messages = queue.Queue()
        self.after_job = None
        self.bind("<Destroy>", self._closed, add="+")
        controls = ttk.Frame(self, padding=(8, 8))
        controls.grid(row=0, column=0, sticky="ew")
        ttk.Label(controls, text="Месяц заказа:").pack(side="left")
        self.month = tk.StringVar(self, _ALL)
        self.combo = ttk.Combobox(controls, state="readonly", width=12, textvariable=self.month, values=(_ALL,))
        self.combo.pack(side="left", padx=(4, 12))
        self.combo.bind("<<ComboboxSelected>>", lambda _e: self.draw())
        ttk.Label(controls, text="Артикул / SKU:").pack(side="left")
        self.search = tk.StringVar(self, article)
        ttk.Entry(controls, width=16, textvariable=self.search).pack(side="left", padx=(4, 12))
        self.import_button = ttk.Button(controls, text="Добавить архивный CSV…", command=self.add_files)
        self.import_button.pack(side="left", padx=4)
        self.refresh_button = ttk.Button(controls, text="Перечитать данные", command=self.load)
        self.refresh_button.pack(side="left", padx=4)
        line = ttk.Frame(self, padding=(8, 0, 8, 5))
        line.grid(row=1, column=0, sticky="ew")
        self.view = tk.StringVar(self, "summary")
        for key, label in (("summary", "По дням и ценам"), ("lines", "Отправления")):
            ttk.Radiobutton(line, text=label, value=key, variable=self.view, command=self.draw).pack(side="left", padx=4)
        self.tables = {}
        for key, spec in (("lines", _DETAIL), ("summary", _SUMMARY)):
            frame = ttk.Frame(self)
            frame.grid(row=2, column=0, sticky="nsew")
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(0, weight=1)
            tree = app._create_tree(frame, [s[0] for s in spec], [s[1] for s in spec], 0,
                                    widths=[s[2] for s in spec])
            self.tables[key] = frame, tree
        self.status = tk.StringVar(self)
        ttk.Label(self, textvariable=self.status, wraplength=980, padding=(8, 6)).grid(row=3, column=0, sticky="w")
        ttk.Label(self, text="Остаток по загруженным операциям = начисления по отправлению − себестоимость − налог. "
                  "Общие расходы магазина и реклама без привязки к отправлению сюда не входят. "
                  "Прочерк означает, что данных для расчёта пока недостаточно.",
                  wraplength=950, padding=(8, 2, 8, 8)).grid(row=4, column=0, sticky="w")
        self.search.trace_add("write", lambda *_: self.draw())
        self.tables["summary"][0].tkraise()
        self.load()

    def _closed(self, event):
        if event.widget is self and self.after_job is not None:
            self.after_cancel(self.after_job)
            self.after_job = None

    def add_files(self):
        paths = filedialog.askopenfilenames(parent=self, title="Заказы Ozon FBO или FBS (CSV)",
                                            filetypes=[("Заказы Ozon (CSV)", "*.csv")])
        if paths:
            self.load(paths)

    def sync_finished(self):
        if self.busy:
            self.reload_pending = True
        else:
            self.load()

    def load(self, paths=()):
        if not self.account:
            self.status.set("Сначала выберите кабинет: Настройки → Ozon Seller → Настроить API.")
            self.import_button.configure(state="disabled")
            return
        if self.busy:
            return
        self.busy = True
        self.status.set("Сверяем сохранённые заказы с исходными начислениями…")
        for button in (self.import_button, self.refresh_button):
            button.configure(state="disabled")
        service, account, messages = self.app.service, self.account, self.messages

        def worker():
            try:
                folder = account_folder(Path(service.paths["exports"]), account)
                warnings = []
                for scheme in SCHEMES:
                    warnings.extend(seed_legacy(service.db, folder, account, scheme, ozon_today()))
                inserted = import_orders(service.db, account, None, paths) if paths else None
                items, notes = analyze_orders(service, account)
                if inserted is not None:
                    warnings.append(f"Новых позиций из CSV: {inserted}.")
                messages.put((items, warnings + notes, None))
            except Exception as error:
                messages.put((None, [], str(error) or "Не удалось прочитать данные."))

        threading.Thread(target=worker, daemon=True).start()
        self.after_job = self.after(120, self._poll)

    def _poll(self):
        self.after_job = None
        try:
            items, notes, error = self.messages.get_nowait()
        except queue.Empty:
            self.after_job = self.after(120, self._poll)
            return
        self.busy = False
        for button in (self.import_button, self.refresh_button):
            button.configure(state="normal")
        if error:
            self.status.set("Не удалось завершить сверку. Последний показанный результат сохранён.")
            messagebox.showerror("Заказы Ozon", error, parent=self)
            return
        self.app.price_analysis_tab.orders_changed()
        if self.reload_pending:
            self.reload_pending = False
            self.load()
            return
        self.items, self.notes = items, notes
        periods = sorted({item.order.accepted[:7] for item in items}, reverse=True)
        self.combo.configure(values=(_ALL, *periods))
        if self.month.get() not in periods:
            self.month.set(_ALL)
        self.draw()

    def draw(self):
        detail = self.view.get() == "lines"
        frame, tree = self.tables[self.view.get()]
        frame.tkraise()
        tree.delete(*tree.get_children())
        needle = self.search.get().strip().casefold()
        rows = [item for item in self.items if (self.month.get() == _ALL or item.order.accepted.startswith(self.month.get()))
                and (needle in item.order.article.casefold() or needle in item.order.sku.casefold())]
        if detail:
            for item in rows:
                o = item.order
                status = status_group(o.status) == "delivered"
                values = (_at(o.accepted), o.article, o.sku, item.scheme[-3:].upper(), o.posting, o.qty, o.status,
                          _at(o.delivered) if status else "—",
                          ", ".join(d.strftime("%d.%m.%Y") for d in sorted(item.operation_days)) or "—",
                          _rub(item.seller/100 if item.seller is not None else None), item.seller_source or "—",
                          _rub(item.site/100 if item.site is not None else None),
                          f"{_rub(o.paid/100)} {o.currency or '(валюта не указана)'}" if o.paid is not None else "—",
                          _rub(item.cash), _rub(item.direct), f"{item.returned:g}" if item.cash is not None else "—", item.reason)
                tree.insert("", "end", values=values)
        else:
            for day, article, sku, price, *nums, direct in group_orders(rows):
                tree.insert("", "end", values=(_at(day), article, sku, _rub(price/100 if price is not None else None),
                                               *("—" if n is None else n for n in nums), _rub(direct)))
        if not self.busy and self.account:
            text = (f"Позиций отправлений: {len(rows)}. Сверено с остатком: {sum(i.direct is not None for i in rows)}."
                    if self.items else "Заказов в хранилище нет. Нажмите «Настройки → Обновить цены и заказы» или добавьте CSV.")
            self.status.set(" ".join([text, *getattr(self, "notes", [])]))

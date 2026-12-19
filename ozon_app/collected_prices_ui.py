"""History of confirmed prices collected by the browser extension."""
from __future__ import annotations

import tkinter as tk
import re
from tkinter import ttk

from .browser_prices import collected_prices
from .browser_prices_ui import money, stamp


def brief_title(title):
    title = re.split(r'\s+купить на OZON\b', title, maxsplit=1, flags=re.IGNORECASE)[0]
    return title if len(title) <= 55 else '…' + title[-52:].lstrip()


class CollectedPricesTab(ttk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, padding=8)
        self.app = app
        self.search = tk.StringVar(self)
        self.status = tk.StringVar(self)
        self._last_observation = None
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=(0, 6))
        ttk.Label(controls, text="Поиск по товару, артикулу или Ozon ID:").pack(side="left")
        ttk.Entry(controls, textvariable=self.search, width=35).pack(side="left", padx=6)
        ttk.Button(controls, text="Обновить", command=self.refresh).pack(side="left", padx=4)
        ttk.Button(controls, text="Привязать карточку…", command=self.open_mappings).pack(side="left", padx=4)
        ttk.Label(self, text="Все подтверждённые цены Ozon по проверкам расширения. Цены за штуку рассчитаны по текущей привязке карточки.", wraplength=1100).pack(anchor="w")
        ttk.Label(self, textvariable=self.status).pack(anchor="w", pady=(3, 6))
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True)
        cols = ("checked", "title", "article", "our_name", "role", "ozon", "qty", "card", "regular", "unit_card", "unit_regular")
        labels = ("Проверено", "Товар на Ozon", "Наш артикул", "Наш товар", "Тип", "Ozon ID", "Шт.", "С банками", "Другие банки", "С банками / шт.", "Другие / шт.")
        widths = (140, 300, 120, 230, 100, 110, 55, 105, 110, 120, 120)
        self.tree = ttk.Treeview(frame, columns=cols, show="headings")
        for col, label, width in zip(cols, labels, widths):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, minwidth=50, stretch=col in ("title", "our_name"))
        vscroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        hscroll = ttk.Scrollbar(frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vscroll.set, xscrollcommand=hscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")
        hscroll.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        self.search.trace_add("write", lambda *_: self.refresh())
        self._timer = self.after(5000, self._poll)
        self.bind("<Destroy>", self._destroyed, add="+")

    def _destroyed(self, event):
        if event.widget is self and self._timer:
            self.after_cancel(self._timer)
            self._timer = None

    def _poll(self):
        self._timer = None
        if (self.app.notebook.select() == str(self.app.cost_catalog_tab)
                and self.app.cost_catalog_tabs.select() == str(self)):
            with self.app.db.read() as con:
                last = con.execute('SELECT MAX(rowid) FROM browser_price_observations').fetchone()[0]
            signature = (str(self.app.db.path), last)
            if signature != self._last_observation:
                self.refresh()
        self._timer = self.after(5000, self._poll)

    def open_mappings(self):
        self.app.notebook.select(self.app.browser_prices_tab)
        self.app.browser_prices_tab.add()

    def refresh(self):
        with self.app.db.read() as con:
            last = con.execute('SELECT MAX(rowid) FROM browser_price_observations').fetchone()[0]
        self._last_observation = (str(self.app.db.path), last)
        self.tree.delete(*self.tree.get_children())
        query = self.search.get().strip().casefold()
        rows = collected_prices(self.app.db)
        shown = 0
        for row in rows:
            title = row["title"] or row["name"] or row["product_id"]
            searchable = " ".join(str(row[key] or "") for key in ("title", "name", "article", "our_product_name", "product_id"))
            if query and query not in searchable.casefold():
                continue
            qty = row["pack_qty"] or 1
            role = "Наш товар" if row["role"] == "own" else "Конкурент" if row["role"] == "competitor" else "Без привязки"
            self.tree.insert("", "end", values=(stamp(row["checked_at"]), brief_title(title), row["article"] or "—",
                row["our_product_name"] or "—", role, row["product_id"], row["pack_qty"] or "—",
                money(row["card_kopecks"]), money(row["regular_kopecks"]),
                money(row["card_kopecks"], qty) if row["pack_qty"] else "—",
                money(row["regular_kopecks"], qty) if row["pack_qty"] else "—"))
            shown += 1
        self.status.set(f"Показано строк: {shown}. Подтверждённый регион: Москва.")

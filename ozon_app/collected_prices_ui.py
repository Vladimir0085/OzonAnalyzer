"""History of confirmed Ozon and Wildberries prices."""
from __future__ import annotations

import tkinter as tk
import re
import time
from tkinter import ttk

from .collected_prices import observations
from .browser_prices_ui import money, stamp
from .competitor_prices_ui import ALL_PLATFORMS, PLATFORM_OZON, PLATFORM_WB

TAB_TITLE = 'Собранные цены конкурентов'


def brief_title(title):
    title = re.split(r'\s+купить на OZON\b', title, maxsplit=1, flags=re.IGNORECASE)[0]
    return title if len(title) <= 55 else '…' + title[-52:].lstrip()


class CollectedPricesTab(ttk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, padding=8)
        self.app = app
        self.search = tk.StringVar(self)
        self.platform = tk.StringVar(self, value=ALL_PLATFORMS)
        self.status = tk.StringVar(self)
        self._last_observation = None
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=(0, 6))
        ttk.Label(controls, text="Площадка:").pack(side="left")
        ttk.Combobox(controls, textvariable=self.platform, state="readonly", width=17,
                     values=(ALL_PLATFORMS, PLATFORM_OZON, PLATFORM_WB)).pack(side="left", padx=6)
        ttk.Label(controls, text="Поиск:").pack(side="left")
        ttk.Entry(controls, textvariable=self.search, width=22).pack(side="left", padx=6)
        ttk.Button(controls, text="Обновить", command=self.refresh).pack(side="left", padx=4)
        ttk.Button(controls, text="Привязать карточку…", command=self.open_mappings).pack(side="left", padx=4)
        ttk.Label(self, text="История цен Ozon и WB. Цена за штуку учитывает текущую привязку. "
                  "У старого импорта WB вторая цена может означать обычную цену без скидки.",
                  wraplength=850).pack(anchor="w")
        ttk.Label(self, textvariable=self.status).pack(anchor="w", pady=(3, 6))
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True)
        cols = ("checked", "platform", "title", "article", "our_name", "role", "id", "qty", "card", "regular",
                "unit_card", "unit_regular", "payment", "region", "source", "freshness")
        labels = ("Проверено", "Площадка", "Карточка", "Наш артикул", "Наш товар", "Тип", "ID", "Шт.",
                  "Льготная", "Вторая", "Льготная / шт.", "Вторая / шт.", "Оплата", "Регион", "Источник", "Свежесть WB")
        widths = (140, 80, 240, 120, 180, 110, 100, 55, 105, 105, 125, 125, 180, 105, 210, 100)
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
        self.platform.trace_add("write", lambda *_: self.refresh())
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
            signature = self._signature()
            if signature != self._last_observation:
                self.refresh()
        self._timer = self.after(5000, self._poll)

    def open_mappings(self):
        if self.platform.get() == PLATFORM_WB:
            self.app.cost_catalog_tabs.select(self.app.competitor_prices_tab)
            self.app.competitor_prices_tab.platform.set(PLATFORM_WB)
            self.app.competitor_prices_tab.refresh(force=True)
            self.app.wb_prices_tab.card_dialog(None)
            return
        self.app.notebook.select(self.app.browser_prices_tab)
        self.app.browser_prices_tab.add()

    def _signature(self):
        with self.app.db.read() as con:
            last = con.execute("""SELECT
                (SELECT MAX(rowid) FROM browser_price_observations),
                (SELECT MAX(id) FROM wb_price_observations),
                (SELECT MAX(julianday(checked_at)) FROM wb_out_of_stock)""").fetchone()
        return (str(self.app.db.path), *last, int(time.time() // 60))

    def refresh(self):
        self._last_observation = self._signature()
        self.tree.delete(*self.tree.get_children())
        query = self.search.get().strip().casefold()
        platform = self.platform.get()
        headings = {
            PLATFORM_OZON: ("С банками", "Другие банки", "С банками / шт.", "Другие / шт."),
            PLATFORM_WB: ("С WB Кошельком", "Без WB Кошелька", "С кошельком / шт.", "Без кошелька / шт."),
            ALL_PLATFORMS: ("Льготная", "Вторая", "Льготная / шт.", "Вторая / шт."),
        }
        for col, title in zip(("card", "regular", "unit_card", "unit_regular"), headings[platform]):
            self.tree.heading(col, text=title)
        rows = observations(self.app.db)
        shown = 0
        for row in rows:
            if platform != ALL_PLATFORMS and row["platform"] != platform:
                continue
            title = row["title"] or row["name"] or row["product_id"]
            searchable = " ".join(str(row[key] or "") for key in
                                  ("title", "name", "article", "our_product_name", "product_id", "source"))
            if query and query not in searchable.casefold():
                continue
            qty = row["pack_qty"] or 1
            role = "Наш товар" if row["role"] == "own" else "Конкурент" if row["role"] == "competitor" else "Без привязки"
            if row["platform"] == PLATFORM_WB:
                role = "Конкурент WB" if row["role"] else "Без привязки"
            displayed_title = brief_title(title) if row["platform"] == PLATFORM_OZON else title
            checked = stamp(row["checked_at"]) if len(row["checked_at"]) > 10 else row["checked_at"]
            self.tree.insert("", "end", values=(checked, row["platform"], displayed_title, row["article"] or "—",
                row["our_product_name"] or "—", role, row["product_id"], row["pack_qty"] or "—",
                money(row["card_kopecks"]), money(row["regular_kopecks"]),
                money(row["card_kopecks"], qty) if row["pack_qty"] else "—",
                money(row["regular_kopecks"], qty) if row["pack_qty"] else "—",
                row["payment"], row["region"], row["source"], row["freshness"] or "—"))
            shown += 1
        self.status.set(f"Показано строк: {shown} из {len(rows)}.")

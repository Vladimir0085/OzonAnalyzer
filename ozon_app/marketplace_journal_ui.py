from __future__ import annotations

import json
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from .marketplace_journal import SOURCES, STATUS_LABELS, recent

PAGE_SIZE = 300


class MarketplaceJournal(tk.Toplevel):
    def __init__(self, owner, db):
        super().__init__(owner)
        self.db = db
        self.pages = [None]
        self.title("Журнал площадок")
        self.geometry("970x570")
        self.minsize(720, 380)
        self.transient(owner.winfo_toplevel())
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=2)
        self.rowconfigure(2, weight=1)
        bar = ttk.Frame(self, padding=8)
        bar.grid(row=0, column=0, sticky="ew")
        self.source = ttk.Combobox(bar, state="readonly", values=("Все источники", *SOURCES), width=21)
        self.source.current(0)
        self.source.pack(side="left")
        self.source.bind("<<ComboboxSelected>>", self.reset)
        ttk.Button(bar, text="Обновить журнал", command=self.refresh).pack(side="left", padx=8)
        self.technical = tk.BooleanVar(self)
        ttk.Checkbutton(bar, text="Показывать запросы API", variable=self.technical, command=self.reset).pack(side="left")
        self.older = ttk.Button(bar, text="Раньше", command=self.show_older)
        self.older.pack(side="right")
        self.newer = ttk.Button(bar, text="Позже", command=self.show_newer)
        self.newer.pack(side="right", padx=4)

        table = ttk.Frame(self, padding=(8, 0))
        table.grid(row=1, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ("time", "source", "operation", "status", "summary")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse")
        for key, label, width in zip(columns, ("Время", "Источник", "Операция", "Итог", "Результат"),
                                     (139, 125, 215, 117, 350)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=75, stretch=key == "summary")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self.show_details)

        pane = ttk.Frame(self, padding=8)
        pane.grid(row=2, column=0, sticky="nsew")
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(0, weight=1)
        self.details = tk.Text(pane, height=6, wrap="word", state="disabled")
        self.details.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(pane, command=self.details.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.details.configure(yscrollcommand=scroll.set)
        self.refresh()

    def reset(self, _event=None):
        self.pages[:] = [None]
        self.refresh()

    def show_older(self):
        self.pages.append(int(next(reversed(self.entries))))
        self.refresh()

    def show_newer(self):
        self.pages.pop()
        self.refresh()

    def refresh(self):
        selected = self.tree.selection()
        rows = recent(self.db, self.source.get() if self.source.current() else "",
                      technical=self.technical.get(), limit=PAGE_SIZE + 1, before=self.pages[-1])
        self.older.configure(state="normal" if len(rows) > PAGE_SIZE else "disabled")
        self.newer.configure(state="normal" if len(self.pages) > 1 else "disabled")
        self.entries = {str(row["id"]): row for row in rows[:PAGE_SIZE]}
        self.tree.delete(*self.tree.get_children())
        for key, row in self.entries.items():
            stamp = datetime.fromtimestamp(row["happened_at"]).strftime("%d.%m.%Y %H:%M:%S")
            self.tree.insert("", "end", iid=key, values=(
                stamp, row["source"], row["operation"], STATUS_LABELS[row["status"]], row["summary"],
            ))
        key = next((key for key in selected if key in self.entries), next(iter(self.entries), None))
        if key:
            self.tree.selection_set(key)
            self.tree.see(key)
        self.show_details()

    def show_details(self, _event=None):
        selected = self.tree.selection()
        if selected:
            row = self.entries[selected[0]]
            lines = [row["summary"]]
            if row["reference"]:
                lines.append("Проверка " + row["reference"])
            lines.extend(json.loads(row["details"]))
        else:
            lines = ["Здесь появятся события после первой операции с площадкой в этой версии."]
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", "\n".join(lines))
        self.details.configure(state="disabled")

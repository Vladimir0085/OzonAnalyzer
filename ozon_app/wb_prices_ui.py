"""«Конкуренты WB»: ручная привязка ссылок Wildberries к нашим артикулам."""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from . import wb_prices as wb


class WbPricesTab(ttk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, padding=8)
        self.app = app
        self.rows: dict[str, object] = {}
        self.filter = tk.StringVar(self)
        ttk.Label(self, text="Конкуренты Wildberries", style="Section.TLabel").pack(anchor="w")
        ttk.Label(
            self,
            text=(
                "Отдельный справочник WB-ссылок конкурентов. Выберите наш активный товар, "
                "укажите полную ссылку на карточку Wildberries и количество штук в упаковке. "
                "Ссылки хранятся отдельно от карточек Ozon и не смешиваются с ними. "
                "Автоматический сбор цен Wildberries и определение лучшей цены WB — "
                "следующий этап; здесь цены не выдумываются и Ozon-данные не меняются."
            ),
            wraplength=1500, justify="left",
        ).pack(anchor="w", pady=(3, 7))
        actions = ttk.Frame(self)
        actions.pack(fill="x", pady=(0, 4))
        self.add_button = ttk.Button(
            actions, text="Добавить WB-конкурента…", style="Accent.TButton", command=self.add,
        )
        self.add_button.pack(side="left")
        self.edit_button = ttk.Button(actions, text="Изменить…", command=self.edit)
        self.edit_button.pack(side="left", padx=(6, 0))
        self.delete_button = ttk.Button(actions, text="Удалить связь", command=self.delete)
        self.delete_button.pack(side="left", padx=(6, 0))
        ttk.Label(actions, text="Поиск:").pack(side="left", padx=(18, 0))
        ttk.Entry(actions, textvariable=self.filter, width=30).pack(side="left", padx=(6, 0))
        self.filter.trace_add("write", lambda *_: self.refresh())
        self.count_var = tk.StringVar(self)
        ttk.Label(actions, textvariable=self.count_var, style="Muted.TLabel").pack(side="left", padx=(10, 0))
        table = ttk.Frame(self)
        table.pack(fill="both", expand=True, pady=(4, 0))
        columns = ("article", "product", "nm", "name", "pack", "url")
        headings = ("Наш артикул", "Наш товар", "WB ID", "Название / продавец WB", "Шт. в упаковке WB", "Ссылка WB")
        widths = (95, 240, 105, 230, 125, 390)
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse")
        for col, heading, width in zip(columns, headings, widths):
            self.tree.heading(col, text=heading)
            self.tree.column(col, width=width, minwidth=55, stretch=col in ("product", "url"))
        vscroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        hscroll = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vscroll.set, xscrollcommand=hscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")
        hscroll.grid(row=1, column=0, sticky="ew")
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree.bind("<Double-1>", lambda _e: self.edit())
        self.refresh()

    def selected(self):
        selected = self.tree.selection()
        return self.rows.get(selected[0]) if selected else None

    def refresh(self) -> None:
        selected = self.selected()
        key = (selected["article"], selected["nm_id"]) if selected else None
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        query = self.filter.get().strip().casefold()
        rows = wb.cards(self.app.db)
        for index, row in enumerate(rows):
            searchable = " ".join(str(row[key] or "") for key in ("article", "our_product_name", "name", "nm_id"))
            if query and query not in searchable.casefold():
                continue
            iid = str(index)
            self.rows[iid] = row
            self.tree.insert("", "end", iid=iid, values=(
                row["article"], row["our_product_name"] or "—", row["nm_id"],
                row["name"], row["pack_qty"], row["url"],
            ))
            if key == (row["article"], row["nm_id"]):
                self.tree.selection_set(iid)
        self.count_var.set(f"Показано WB-ссылок: {len(self.rows)} из {len(rows)}")

    def add(self) -> None:
        self.card_dialog(None)

    def edit(self) -> None:
        row = self.selected()
        if row is None:
            messagebox.showinfo("Конкуренты WB", "Сначала выберите WB-ссылку.", parent=self)
            return
        self.card_dialog(row)

    def delete(self) -> None:
        row = self.selected()
        if row is None:
            messagebox.showinfo("Конкуренты WB", "Сначала выберите WB-ссылку.", parent=self)
            return
        if messagebox.askyesno(
            "Конкуренты WB",
            f"Удалить WB-ссылку {row['nm_id']} от артикула {row['article']}? Ozon-ссылки и цены не изменятся.",
            parent=self,
        ):
            wb.delete_card(self.app.db, row["article"], row["nm_id"])
            self.refresh()

    def card_dialog(self, record) -> None:
        db = self.app.db
        products = [p for p in db.list_products(active_only=True) if p.active]
        if not products:
            messagebox.showinfo("Конкуренты WB", "В справочнике нет активных товаров.", parent=self)
            return
        win = tk.Toplevel(self)
        win.title("WB-конкурент" if not record else "Изменить WB-конкурента")
        win.transient(self.app)
        win.resizable(False, False)
        form = ttk.Frame(win, padding=15)
        form.pack(fill="both")
        labels = {f"{p.article} — {p.name}": p.article for p in products}
        initial = next((label for label, article in labels.items() if record and article == record["article"]), next(iter(labels)))
        article = tk.StringVar(win, initial)
        name = tk.StringVar(win, record["name"] if record else "")
        url = tk.StringVar(win, record["url"] if record else "")
        qty = tk.StringVar(win, str(record["pack_qty"] if record else 1))
        fields = (
            ("Наш артикул", ttk.Combobox(form, textvariable=article, values=list(labels), state="readonly", width=58)),
            ("Название / продавец WB (необязательно)", ttk.Entry(form, textvariable=name, width=62)),
            ("Полная ссылка Wildberries", ttk.Entry(form, textvariable=url, width=62)),
            ("Штук в упаковке WB", ttk.Entry(form, textvariable=qty, width=10)),
        )
        for index, (label, widget) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=index, column=0, sticky="w", pady=4)
            widget.grid(row=index, column=1, sticky="ew", pady=4, padx=(6, 0))
        error = tk.StringVar(win)
        ttk.Label(form, textvariable=error, wraplength=530).grid(row=len(fields), column=0, columnspan=2, sticky="w")
        ttk.Label(
            form, text="Например: https://www.wildberries.ru/catalog/123456789/detail.aspx",
            style="Muted.TLabel",
        ).grid(row=len(fields)+1, column=0, columnspan=2, sticky="w", pady=(3, 0))

        def save() -> None:
            try:
                parsed_qty = int(qty.get().strip())
                chosen = labels[article.get()]
                nm = wb.save_card(db, chosen, url.get(), name.get(), parsed_qty)
                if record and (chosen, nm) != (record["article"], record["nm_id"]):
                    wb.delete_card(db, record["article"], record["nm_id"])
            except (ValueError, KeyError, OSError) as exc:
                error.set(str(exc))
                return
            win.destroy()
            self.refresh()

        buttons = ttk.Frame(form)
        buttons.grid(row=len(fields)+2, column=1, sticky="e", pady=(9, 0))
        ttk.Button(buttons, text="Сохранить", style="Accent.TButton", command=save).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="Отмена", command=win.destroy).pack(side="left")
        win.bind("<Escape>", lambda _e: win.destroy())

"""«Конкуренты WB»: ручная привязка ссылок Wildberries к нашим артикулам."""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from . import wb_prices as wb
from .wb_chrome import collect_card


from .marketplace_journal import WB_CHROME, outcome, record, rub


class WbPricesTab(ttk.Frame):
    def __init__(self, app, parent, *, selected_callback=None, on_refresh=None):
        super().__init__(parent, padding=8)
        self.app = app
        self.selected_callback = selected_callback
        self.on_refresh = on_refresh
        self._initializing = True
        self.rows: dict[str, object] = {}
        self.filter = tk.StringVar(self)
        ttk.Label(self, text="Конкуренты Wildberries", style="Section.TLabel").pack(anchor="w")
        ttk.Label(
            self,
            text=(
                "Отдельный справочник WB-ссылок конкурентов. Выберите наш активный товар, "
                "укажите полную ссылку на карточку Wildberries и количество штук в упаковке. "
                "Ссылки хранятся отдельно от карточек Ozon и не смешиваются с ними. "
                "Минимум WB рассчитывается по цене за штуку только из наблюдений за последние 24 часа. "
                "Более старые цены видны в истории и помечены как устаревшие. "
                "Обновление читает обе цены из обычного Chrome с городом Москва. "
                "Во время проверки Chrome открывает временные вкладки."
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
        self.price_button = ttk.Button(actions, text="Внести цену WB…", command=self.enter_price)
        self.price_button.pack(side="left", padx=(6, 0))
        self.check_button = ttk.Button(actions, text="Обновить выбранную", command=self.check_selected)
        self.check_button.pack(side="left", padx=(6, 0))
        self.check_all_button = ttk.Button(actions, text="Обновить все", command=self.check_all)
        self.check_all_button.pack(side="left", padx=(6, 0))
        self.cancel_button = ttk.Button(actions, text="Остановить", command=self.cancel_check, state="disabled")
        self.cancel_button.pack(side="left", padx=(6, 0))
        self.history_button = ttk.Button(actions, text="История…", command=self.show_history)
        self.history_button.pack(side="left", padx=(6, 0))
        ttk.Label(actions, text="Поиск:").pack(side="left", padx=(18, 0))
        ttk.Entry(actions, textvariable=self.filter, width=30).pack(side="left", padx=(6, 0))
        self.filter.trace_add("write", lambda *_: self.refresh())
        self.count_var = tk.StringVar(self)
        ttk.Label(actions, textvariable=self.count_var, style="Muted.TLabel").pack(side="left", padx=(10, 0))
        self.check_status = tk.StringVar(self, "")
        ttk.Label(self, textvariable=self.check_status, wraplength=1500, justify="left").pack(anchor="w")
        self._check_events: queue.Queue = queue.Queue()
        self._check_stop = threading.Event()
        self._check_job = None
        self._check_total = 0
        self._check_done = 0
        self._check_saved = 0
        self._check_errors: list[str] = []
        table = ttk.Frame(self)
        table.pack(fill="both", expand=True, pady=(4, 0))
        columns = ("article", "product", "nm", "name", "pack", "price", "unit", "checked", "url")
        headings = ("Наш артикул", "Наш товар", "WB ID", "Название / продавец WB", "Шт. в упаковке WB", "Цена WB за упаковку", "WB ₽/шт.", "Проверено", "Ссылка WB")
        widths = (95, 220, 105, 200, 125, 125, 95, 140, 350)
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
        self._initializing = False

    def selected(self):
        if self.selected_callback is not None:
            return self.selected_callback()
        selected = self.tree.selection()
        return self.rows.get(selected[0]) if selected else None

    def check_selected(self) -> None:
        from .competitor_checks import wb_enabled
        if not wb_enabled(self.app.db):
            messagebox.showinfo("Цены WB", "Проверка конкурентов WB отключена в настройках.", parent=self)
            return
        row = self.selected()
        if row is None:
            messagebox.showinfo("Цены WB", "Сначала выберите WB-ссылку.", parent=self)
            return
        self._start_check([row])

    def check_all(self) -> None:
        from .competitor_checks import wb_enabled
        if not wb_enabled(self.app.db):
            messagebox.showinfo("Цены WB", "Проверка конкурентов WB отключена в настройках.", parent=self)
            return
        # One WB card can be linked to several of our products; read it once.
        unique = {str(row["nm_id"]): row for row in wb.cards(self.app.db) if row["active"]}
        if not unique:
            messagebox.showinfo("Цены WB", "Нет WB-ссылок активных товаров.", parent=self)
            return
        self._start_check(list(unique.values()))

    def _start_check(self, rows) -> None:
        if self._check_job is not None:
            return
        self._check_stop.clear()
        self._check_done = 0
        self._check_saved = 0
        self._check_errors = []
        self._check_total = len(rows)
        self._check_db = self.app.db
        self._check_results = {str(row["nm_id"]): None for row in rows}
        record(self._check_db, WB_CHROME, "Ручная проверка цен", "started",
               f"Карточек в задании: {self._check_total}.")
        self.check_button.configure(state="disabled")
        self.check_all_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.check_status.set(f"Проверка WB: 0 из {self._check_total}. Chrome будет открывать карточки по очереди.")

        def worker() -> None:
            try:
                import pythoncom
                pythoncom.CoInitialize()
                for row in rows:
                    if self._check_stop.is_set():
                        break
                    try:
                        quote = collect_card(str(row["nm_id"]), str(row["url"]))
                        self._check_events.put(("quote", quote))
                    except Exception as exc:
                        self._check_events.put(("error", (str(row["nm_id"]), f"WB {row['nm_id']}: {exc}")))
                pythoncom.CoUninitialize()
            except Exception as exc:
                self._check_events.put(("fatal", f"Не удалось запустить проверку WB: {exc}"))
            finally:
                self._check_events.put(("finished", None))

        threading.Thread(target=worker, name="wb-price-check", daemon=True).start()
        self._check_job = self.after(150, self._poll_check)

    def cancel_check(self) -> None:
        self._check_stop.set()
        self.cancel_button.configure(state="disabled")
        self.check_status.set("Останавливаем после текущей WB-карточки…")

    def _poll_check(self) -> None:
        finished = False
        changed = False
        while True:
            try:
                kind, value = self._check_events.get_nowait()
            except queue.Empty:
                break
            if kind == "finished":
                finished = True
                continue
            if kind == "fatal":
                self._check_errors.append(value)
                continue
            self._check_done += 1
            if kind == "quote":
                try:
                    wb.record_price(
                        self._check_db, value.nm_id, value.wallet_kopecks,
                        regular_kopecks=value.no_wallet_kopecks,
                        checked_at=value.checked_at, region=value.region,
                        payment="WB Кошелёк", source="Chrome WB",
                        comment=f"Карточка WB: {value.name}"[:200],
                    )
                except Exception as exc:
                    error = f"WB {value.nm_id}: не удалось сохранить цену: {exc}"
                    self._check_errors.append(error)
                    self._check_results[str(value.nm_id)] = error
                else:
                    self._check_saved += 1
                    self._check_results[str(value.nm_id)] = (
                        f"WB {value.nm_id} · {value.name} · {value.region}: "
                        f"с Кошельком {rub(value.wallet_kopecks)}; без Кошелька {rub(value.no_wallet_kopecks)}.")
                    changed = True
            else:
                nm_id, error = value
                self._check_errors.append(error)
                self._check_results[nm_id] = error
            self.check_status.set(f"Проверка WB: {self._check_done} из {self._check_total}; ошибок: {len(self._check_errors)}.")
        if changed:
            self.refresh()
            self.app.price_ladder_tab.refresh()
        if finished:
            self._check_job = None
            self.check_button.configure(state="normal")
            self.check_all_button.configure(state="normal")
            self.cancel_button.configure(state="disabled")
            saved = self._check_saved
            missing = self._check_total - self._check_done
            summary = f"WB: сохранено {saved} из {self._check_total} новых цен."
            cancelled = self._check_stop.is_set() and missing
            status = "cancelled" if cancelled else outcome(saved, self._check_total)
            reason = ("остановлено пользователем" if cancelled else
                      self._check_errors[-1] if self._check_errors else "нет результата")
            details = [detail or f"WB {nm_id}: не проверена. {reason}."
                       for nm_id, detail in self._check_results.items()]
            record(self._check_db, WB_CHROME, "Ручная проверка цен", status, summary, details)
            if missing:
                summary += f" Не проверено: {missing}."
            if self._check_errors:
                summary += " Ошибки: " + "; ".join(self._check_errors[:5])
                if len(self._check_errors) > 5:
                    summary += f"; ещё {len(self._check_errors) - 5}."
            self.check_status.set(summary)
            if self._check_errors or missing:
                messagebox.showwarning("Проверка WB неполная", summary, parent=self)
            else:
                messagebox.showinfo("Проверка WB завершена", summary, parent=self)
        else:
            self._check_job = self.after(150, self._poll_check)

    def refresh(self) -> None:
        selected = self.selected()
        key = (selected["article"], selected["nm_id"]) if selected else None
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        query = self.filter.get().strip().casefold()
        rows = wb.cards(self.app.db)
        latest = wb.latest_prices(self.app.db)
        stale_count = 0
        for index, row in enumerate(rows):
            searchable = " ".join(str(row[key] or "") for key in ("article", "our_product_name", "name", "nm_id"))
            if query and query not in searchable.casefold():
                continue
            iid = str(index)
            self.rows[iid] = row
            obs = latest.get(str(row["nm_id"]))
            stale = obs is not None and not wb.price_is_current(obs)
            stale_count += int(stale)
            price = "—" if obs is None or stale else f"{obs['price_kopecks'] / 100:.2f} ₽".replace(".", ",")
            unit = "—" if obs is None or stale else f"{obs['price_kopecks'] / 100 / row['pack_qty']:.2f}".replace(".", ",") + " ₽/шт."
            checked = "—" if obs is None else obs["checked_at"][:16].replace("T", " ")
            if stale:
                checked += " · устарела"
            self.tree.insert("", "end", iid=iid, values=(
                row["article"], row["our_product_name"] or "—", row["nm_id"],
                row["name"], row["pack_qty"], price, unit, checked, row["url"],
            ))
            if key == (row["article"], row["nm_id"]):
                self.tree.selection_set(iid)
        self.count_var.set(
            f"Показано WB-ссылок: {len(self.rows)} из {len(rows)}"
            + (f" · устаревших цен: {stale_count}" if stale_count else "")
        )
        if not self._initializing and self.on_refresh is not None:
            self.on_refresh()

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

    def enter_price(self) -> None:
        """Ручное наблюдение WB с сохранением источника и времени."""
        row = self.selected()
        if row is None:
            messagebox.showinfo("Цена WB", "Сначала выберите WB-ссылку.", parent=self)
            return
        win = tk.Toplevel(self)
        win.title("Внести цену WB вручную")
        win.transient(self.app); win.resizable(False, False)
        form = ttk.Frame(win, padding=15); form.pack(fill="both")
        latest = wb.latest_prices(self.app.db).get(str(row["nm_id"]))
        # A new manual observation must come from a new check, not a copied old price.
        price = tk.StringVar(win, "")
        regular = tk.StringVar(win, "")
        region = tk.StringVar(win, latest["region"] if latest else "Москва")
        payment = tk.StringVar(win, latest["payment"] if latest else "WB Кошелёк")
        comment = tk.StringVar(win, "")
        fields = (
            ("Цена WB за упаковку, ₽", ttk.Entry(form, textvariable=price, width=28)),
            ("Цена без WB Кошелька, ₽ (необязательно)", ttk.Entry(form, textvariable=regular, width=28)),
            ("Регион / ПВЗ", ttk.Entry(form, textvariable=region, width=30)),
            ("Способ оплаты / условие", ttk.Entry(form, textvariable=payment, width=30)),
            ("Примечание", ttk.Entry(form, textvariable=comment, width=30)),
        )
        for index, (label, widget) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=index, column=0, sticky="w", pady=4)
            widget.grid(row=index, column=1, sticky="ew", pady=4, padx=(6, 0))
        ttk.Label(
            form, text=f"{row['article']} · WB {row['nm_id']} · {row['name']} · упаковка {row['pack_qty']} шт.",
            style="Muted.TLabel",
        ).grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=(2, 4))
        ttk.Label(
            form, text="Введите цену после новой проверки карточки WB: сохранение создаст наблюдение с текущим временем.",
            style="Muted.TLabel", wraplength=500,
        ).grid(row=len(fields)+1, column=0, columnspan=2, sticky="w", pady=(2, 4))
        error = tk.StringVar(win)
        ttk.Label(form, textvariable=error, wraplength=500).grid(row=len(fields)+2, column=0, columnspan=2, sticky="w")

        def rub(value: str) -> int:
            from decimal import Decimal, ROUND_HALF_UP
            from decimal import InvalidOperation
            try:
                amount = Decimal(value.strip().replace(" ", "").replace(",", ".").removesuffix("₽"))
                if not amount.is_finite() or amount <= 0:
                    raise InvalidOperation
                return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            except (InvalidOperation, ValueError, AttributeError):
                raise ValueError("Введите положительную цену в рублях, например 389,50.") from None

        def save() -> None:
            try:
                value = rub(price.get())
                old = rub(regular.get()) if regular.get().strip() else None
                wb.record_price(
                    self.app.db, row["nm_id"], value, regular_kopecks=old,
                    region=region.get(), payment=payment.get(), source="manual", comment=comment.get(),
                )
            except (ValueError, OSError) as exc:
                error.set(str(exc)); return
            win.destroy(); self.refresh()

        buttons = ttk.Frame(form); buttons.grid(row=len(fields)+3, column=1, sticky="e", pady=(8, 0))
        ttk.Button(buttons, text="Сохранить", style="Accent.TButton", command=save).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="Отмена", command=win.destroy).pack(side="left")

    def show_history(self) -> None:
        row = self.selected()
        if row is None:
            messagebox.showinfo("История цен WB", "Сначала выберите WB-ссылку.", parent=self)
            return
        win = tk.Toplevel(self); win.title(f"История цен WB · {row['nm_id']}"); win.geometry("850x420")
        ttk.Label(
            win, text="Для новых записей вторая цена — без WB Кошелька. В старых импортированных записях значение могло означать обычную цену без скидки.",
            wraplength=820, justify="left",
        ).pack(anchor="w", padx=5, pady=5)
        columns = ("checked", "price", "regular", "region", "payment", "source", "comment")
        tree = ttk.Treeview(win, columns=columns, show="headings")
        for col, title in zip(columns, ("Проверено", "С кошельком", "Вторая цена", "Регион", "Оплата", "Источник", "Примечание")):
            tree.heading(col, text=title); tree.column(col, width=120, stretch=col == "comment")
        for obs in wb.history(self.app.db, row["nm_id"]):
            regular = "—" if obs["regular_kopecks"] is None else f"{obs['regular_kopecks'] / 100:.2f} ₽".replace(".", ",")
            tree.insert("", "end", values=(obs["checked_at"].replace("T", " "), f"{obs['price_kopecks'] / 100:.2f} ₽".replace(".", ","), regular, obs["region"], obs["payment"], obs["source"], obs["comment"]))
        scroll = ttk.Scrollbar(win, command=tree.yview); tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y"); tree.pack(side="left", fill="both", expand=True)

    def card_dialog(self, record, *, initial_article=None) -> None:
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
        chosen_article = record["article"] if record else initial_article
        initial = next((label for label, article in labels.items() if chosen_article == article), next(iter(labels)))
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

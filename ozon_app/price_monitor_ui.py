from __future__ import annotations

import queue
import sqlite3
import sys
import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from .price_monitor_storage import latest_prices, price_events, save_snapshots
from .seller_credentials import forget_credentials, load_credentials, save_credentials
from .seller_prices import SELLER_PRICE, SITE_PRICE, PriceSyncResult, SellerCredentials, SellerPriceClient, SellerPriceError


_AUTO_CHECK_MS = 3 * 60 * 60 * 1000
_AUTO_SETTING = "ozon_price_monitor_auto"


class PriceMonitor:
    def __init__(self, app):
        self.app = app
        self.dialog = None
        self.credentials = None
        self.status = tk.StringVar(master=app, value="Подключите кабинет Ozon Seller.")
        self.auto_job = self.queue_job = None
        self.pending = None
        self.results = queue.Queue()
        try:
            self.credentials = load_credentials()
            if self.credentials:
                self.status.set("Кабинет подключён. Можно обновить цены.")
        except (OSError, ValueError, KeyError, TypeError):
            self.status.set("Не удалось прочитать сохранённый ключ Ozon. Введите его заново.")
        app.bind("<Destroy>", self._on_destroy, add="+")
        if self.credentials and self.auto_enabled:
            self.auto_job = app.after(3000, self._auto_check)

    @property
    def auto_enabled(self) -> bool:
        return self.app.db.get_setting(_AUTO_SETTING, "0") == "1"

    def open(self) -> None:
        if self.dialog is None:
            self.dialog = PriceMonitorDialog(self)
        else:
            self.dialog.lift()
            self.dialog.focus_set()

    def connect(self, client_id: str, key: str, auto_enabled: bool) -> None:
        if self.pending:
            return
        if not key and self.credentials and self.credentials.client_id == client_id:
            key = self.credentials.api_key
        credentials = SellerCredentials(client_id, key)
        save_credentials(credentials)
        self.app.db.set_setting(_AUTO_SETTING, "1" if auto_enabled else "0")
        self.credentials = credentials
        if self.dialog:
            self.dialog.key.set("")
        self.refresh()

    def disconnect(self) -> None:
        if self.pending:
            return
        forget_credentials()
        self.app.db.set_setting(_AUTO_SETTING, "0")
        self.credentials = None
        self._cancel_auto()
        self.status.set("Кабинет отключён. Сохранённый журнал остался в базе.")
        self._render()

    def refresh(self) -> None:
        if self.pending or not self.credentials:
            return
        self._cancel_auto()
        database, credentials = self.app.db, self.credentials
        self.pending = database, credentials
        self.status.set("Получаем цены и товарный отчёт Ozon…")
        self._render()

        def fetch() -> None:
            try:
                result = SellerPriceClient(credentials).sync()
            except SellerPriceError as exc:
                self.results.put(str(exc))
            except Exception:
                self.results.put("Не удалось обработать ответ Ozon.")
            else:
                self.results.put(result)

        threading.Thread(target=fetch, daemon=True).start()
        self.queue_job = self.app.after(200, self._finish)

    def _finish(self) -> None:
        self.queue_job = None
        try:
            result = self.results.get_nowait()
        except queue.Empty:
            self.queue_job = self.app.after(200, self._finish)
            return
        database, credentials = self.pending
        self.pending = None
        if database is not self.app.db:
            self.status.set("Хранилище изменилось. Обновите цены заново.")
        elif isinstance(result, PriceSyncResult):
            try:
                added, changed = save_snapshots(database, credentials.client_id, result.snapshots)
            except sqlite3.Error:
                self.status.set("Цены получены, но сохранить журнал не удалось.")
            else:
                count = len(result.snapshots[0].prices)
                if not count:
                    self.status.set("Ozon не вернул цены в рублях. Последние сохранённые цены оставлены.")
                else:
                    check = _local_time(result.snapshots[0].observed_at)
                    text = f"Проверено {check} · Цена продавца: {count} арт. · Первых наблюдений: {added} · Изменений: {changed}."
                    if result.site_error:
                        text += " Цена на сайте не обновилась: " + result.site_error
                    elif len(result.snapshots) > 1:
                        site_count = len(result.snapshots[1].prices)
                        text += f" Цена на сайте: {site_count} арт." if site_count else " В отчёте нет доступных цен на сайте."
                    self.status.set(text)
        else:
            self.status.set(result)
        if self.credentials and self.auto_enabled:
            self.auto_job = self.app.after(_AUTO_CHECK_MS, self._auto_check)
        self._render()

    def _render(self) -> None:
        if self.dialog:
            self.dialog.render()

    def _auto_check(self) -> None:
        self.auto_job = None
        if self.auto_enabled:
            self.refresh()

    def _cancel_auto(self) -> None:
        if self.auto_job is not None:
            self.app.after_cancel(self.auto_job)
            self.auto_job = None

    def _on_destroy(self, event) -> None:
        if event.widget is not self.app:
            return
        self._cancel_auto()
        if self.queue_job is not None:
            self.app.after_cancel(self.queue_job)
            self.queue_job = None


class PriceMonitorDialog(tk.Toplevel):
    def __init__(self, monitor: PriceMonitor):
        app = monitor.app
        super().__init__(app)
        self.monitor = monitor
        self.title("Мониторинг цен Ozon")
        self.geometry("1060x680")
        self.minsize(815, 490)
        self.transient(app)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _event: self.destroy())
        self.columnconfigure(0, weight=1)
        self.rowconfigure(4, weight=1)

        form = ttk.Frame(self, padding=(12, 10, 12, 4))
        form.grid(row=0, column=0, sticky="ew")
        ttk.Label(form, text="Client ID:").grid(row=0, column=0, sticky="w")
        self.client_id = tk.StringVar(master=self, value=monitor.credentials.client_id if monitor.credentials else "")
        self.client_field = ttk.Entry(form, textvariable=self.client_id, width=14)
        self.client_field.grid(row=0, column=1, padx=(6, 12))
        ttk.Label(form, text="API-ключ:").grid(row=0, column=2, sticky="w")
        self.key = tk.StringVar(master=self)
        self.key_field = ttk.Entry(form, textvariable=self.key, show="*", width=27)
        self.key_field.grid(row=0, column=3, padx=(6, 8))
        self.connect_button = ttk.Button(form, text="Сохранить и проверить", command=self._connect)
        self.connect_button.grid(row=0, column=4, padx=(0, 5))
        self.disconnect_button = ttk.Button(form, text="Отключить", command=self._disconnect)
        self.disconnect_button.grid(row=0, column=5)
        self.auto = tk.BooleanVar(master=self, value=monitor.auto_enabled if monitor.credentials else True)
        self.auto_check = ttk.Checkbutton(form, text="Проверять каждые 3 часа, пока программа открыта", variable=self.auto)
        self.auto_check.grid(row=1, column=0, columnspan=6, sticky="w", pady=(5, 0))
        hint = ("Ключ только для чтения. Сохранённый ключ можно не вводить повторно."
                if sys.platform == "win32" else "Ключ только для чтения. На этой системе ключ хранится до выхода.")
        ttk.Label(self, text=hint, style="Muted.TLabel").grid(row=1, column=0, sticky="w", padx=12)
        ttk.Label(self, textvariable=monitor.status, wraplength=780).grid(row=2, column=0, sticky="w", padx=12, pady=8)

        toolbar = ttk.Frame(self, padding=(12, 0, 12, 6))
        toolbar.grid(row=3, column=0, sticky="ew")
        self.refresh_button = ttk.Button(toolbar, text="Обновить цены", command=monitor.refresh)
        self.refresh_button.pack(side="left")
        ttk.Label(toolbar, text="Артикул:").pack(side="left", padx=(14, 4))
        self.article = tk.StringVar(master=self)
        ttk.Entry(toolbar, textvariable=self.article, width=20).pack(side="left")
        self.article.trace_add("write", lambda *_: self.render())

        tabs = ttk.Notebook(self)
        tabs.grid(row=4, column=0, sticky="nsew", padx=12, pady=(0, 5))
        self.prices = self._table(tabs, "Последние цены",
            ("Артикул", "Цена продавца, ₽", "Проверено", "Цена на сайте, ₽", "Проверено"),
            (140, 125, 152, 125, 152))
        self.events = self._table(tabs, "Журнал изменений",
            ("Обнаружено", "Артикул", "Источник", "Было, ₽", "Стало, ₽"),
            (152, 140, 135, 110, 110))
        ttk.Label(self, style="Muted.TLabel", wraplength=780, text=(
            "Цена сайта из отчёта Ozon без выбора региона. Время указано по часам компьютера. "
            "Журнал: последние 500 записей; пустое «Было» означает первое наблюдение."
        )).grid(row=5, column=0, sticky="w", padx=12, pady=(0, 10))
        self.render()

    def _table(self, tabs, title, columns, widths):
        frame = ttk.Frame(tabs)
        tabs.add(frame, text=title)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        tree = ttk.Treeview(frame, columns=tuple(range(len(columns))), show="headings")
        for index, (name, width) in enumerate(zip(columns, widths)):
            tree.heading(index, text=name)
            tree.column(index, width=width, minwidth=80, anchor="w")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        return tree

    def _connect(self) -> None:
        try:
            self.monitor.connect(self.client_id.get().strip(), self.key.get().strip(), self.auto.get())
        except (OSError, SellerPriceError, sqlite3.Error) as exc:
            self.monitor.status.set(str(exc) if isinstance(exc, SellerPriceError) else "Не удалось сохранить настройки подключения.")

    def _disconnect(self) -> None:
        try:
            self.monitor.disconnect()
        except (OSError, sqlite3.Error):
            self.monitor.status.set("Не удалось удалить ключ Ozon.")
        else:
            self.key.set("")

    def render(self) -> None:
        waiting = self.monitor.pending is not None
        credentials = self.monitor.credentials
        for control in (self.connect_button, self.client_field, self.key_field, self.auto_check):
            control.configure(state="disabled" if waiting else "normal")
        for control in (self.refresh_button, self.disconnect_button):
            control.configure(state="disabled" if waiting or not credentials else "normal")
        query = self.article.get().strip().casefold()
        for table in (self.prices, self.events):
            table.delete(*table.get_children())
        if not credentials:
            return
        db, account = self.monitor.app.db, credentials.client_id
        rows = latest_prices(db, account)
        grouped = {}
        for row in rows:
            if query in row["article"].casefold():
                grouped.setdefault(row["article"], {})[row["kind"]] = row
        for article, kinds in grouped.items():
            values = [article]
            for kind in (SELLER_PRICE, SITE_PRICE):
                row = kinds.get(kind)
                values.extend((_money(row["price_kopecks"]), _local_time(row["confirmed_at"])) if row else ("—", "—"))
            self.prices.insert("", "end", values=values)
        # An exact article match selects the last events for that article even during a large catalog refresh.
        article = next((row["article"] for row in rows if row["article"].casefold() == query), "")
        for row in price_events(db, account, article):
            if query in row["article"].casefold():
                self.events.insert("", "end", values=(
                    _local_time(row["observed_at"]), row["article"],
                    "Продавец" if row["kind"] == SELLER_PRICE else "Сайт Ozon",
                    _money(row["previous_kopecks"]), _money(row["price_kopecks"]),
                ))

    def destroy(self) -> None:
        self.monitor.dialog = None
        super().destroy()


def _local_time(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone().strftime("%d.%m.%Y %H:%M")


def _money(kopecks: int | None) -> str:
    return "—" if kopecks is None else f"{kopecks // 100},{kopecks % 100:02}"

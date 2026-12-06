from __future__ import annotations

import queue
import sqlite3
import sys
import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from .price_monitor_storage import last_price_account, save_snapshots
from .seller_credentials import forget_credentials, load_credentials, save_credentials
from .seller_prices import PriceSyncResult, SellerCredentials, SellerPriceClient, SellerPriceError


_AUTO_CHECK_MS = 3 * 60 * 60 * 1000
_AUTO_SETTING = "ozon_price_monitor_auto"


class PriceMonitor:
    def __init__(self, app):
        self.app = app
        self.dialog = None
        self.on_change = None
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
            self.status.set("Не удалось прочитать сохранённый ключ Ozon. Скопируйте его заново из Ozon Seller.")
        app.bind("<Destroy>", self._on_destroy, add="+")
        if self.credentials and self.auto_enabled:
            self.auto_job = app.after(3000, self._auto_check)

    @property
    def auto_enabled(self) -> bool:
        return self.app.db.get_setting(_AUTO_SETTING, "0") == "1"

    @property
    def account_id(self) -> str | None:
        if self.credentials:
            return self.credentials.client_id
        return last_price_account(self.app.db)

    def open(self) -> None:
        if self.dialog is None:
            self.dialog = SellerConnectionDialog(self)
        else:
            self.dialog.lift()
            self.dialog.focus_set()

    def connect(self, client_id: str, key: str, auto_enabled: bool) -> None:
        if self.pending or getattr(getattr(self.app, "seller_sync_panel", None), "busy", False):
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
        if self.pending or getattr(getattr(self.app, "seller_sync_panel", None), "busy", False):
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
        if getattr(getattr(self.app, "seller_sync_panel", None), "busy", False):
            if self.auto_enabled and self.auto_job is None:
                self.auto_job = self.app.after(15000, self._auto_check)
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
        if self.on_change:
            self.on_change()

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


class SellerConnectionDialog(tk.Toplevel):
    """A connection setup window. All prices are shown in the catalog tab."""

    def __init__(self, monitor: PriceMonitor):
        app = monitor.app
        super().__init__(app)
        self.monitor = monitor
        self.title("Подключение Ozon Seller")
        self.transient(app)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _event: self.destroy())

        form = ttk.Frame(self, padding=14)
        form.grid(sticky="nsew")
        form.columnconfigure(1, weight=1)
        ttk.Label(
            form, text="Скопируйте Client ID в Ozon Seller и нажмите «Вставить Client ID».\n"
                       "Затем скопируйте ключ только для чтения и нажмите «Вставить API-ключ».",
            justify="left",
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        self.client_id = tk.StringVar(master=self, value=monitor.credentials.client_id if monitor.credentials else "")
        self.key = tk.StringVar(master=self)
        self.client_field, self.paste_client_button = self._clipboard_field(
            form, 1, "Client ID", self.client_id, "client_id",
        )
        self.key_field, self.paste_key_button = self._clipboard_field(
            form, 2, "API-ключ", self.key, "key", show="*",
        )
        hint = ("Сохранённый ключ повторно вставлять не нужно."
                if sys.platform == "win32" else "На этой системе ключ хранится до выхода из программы.")
        ttk.Label(form, text=hint, style="Muted.TLabel").grid(
            row=3, column=0, columnspan=3, sticky="w",
        )

        self.auto = tk.BooleanVar(master=self, value=monitor.auto_enabled if monitor.credentials else True)
        self.auto_check = ttk.Checkbutton(form, text="Проверять цены каждые 3 часа, пока программа открыта", variable=self.auto)
        self.auto_check.grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.feedback = tk.StringVar(master=self)
        ttk.Label(form, textvariable=self.feedback, wraplength=470).grid(
            row=5, column=0, columnspan=3, sticky="w",
        )
        ttk.Label(form, textvariable=monitor.status, wraplength=470).grid(
            row=6, column=0, columnspan=3, sticky="w", pady=8,
        )

        actions = ttk.Frame(form)
        actions.grid(row=7, column=0, columnspan=3, sticky="w")
        self.connect_button = ttk.Button(actions, text="Сохранить и проверить", command=self._connect)
        self.connect_button.pack(side="left", padx=(0, 8))
        self.disconnect_button = ttk.Button(actions, text="Отключить", command=self._disconnect)
        self.disconnect_button.pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="Закрыть", command=self.destroy).pack(side="left")
        self.render()

    def _clipboard_field(self, parent, row, label, variable, field, *, show=""):
        ttk.Label(parent, text=label + ":").grid(row=row, column=0, sticky="w")
        entry = ttk.Entry(parent, textvariable=variable, state="readonly", show=show, width=30)
        entry.grid(row=row, column=1, sticky="ew", padx=8, pady=3)
        button = ttk.Button(parent, text="Вставить " + label, command=lambda: self._paste(field))
        button.grid(row=row, column=2, sticky="ew")

        def paste(_event=None):
            self._paste(field)
            return "break"

        def shortcut(event):
            # Windows keycode is layout-independent: Ctrl+V also works in Russian.
            if event.keysym.casefold() == "v" or (sys.platform == "win32" and event.keycode == 0x56):
                return paste(event)
            return None

        menu = tk.Menu(entry, tearoff=False)
        menu.add_command(label="Вставить", command=paste)

        def popup(event):
            if not self.monitor.pending:
                try:
                    menu.tk_popup(event.x_root, event.y_root)
                finally:
                    menu.grab_release()
            return "break"

        entry.bind("<<Paste>>", paste)
        entry.bind("<Control-KeyPress>", shortcut)
        entry.bind("<Button-3>", popup)
        return entry, button

    def _paste(self, field: str) -> None:
        if self.monitor.pending:
            return
        try:
            value = self.clipboard_get().strip()
        except tk.TclError:
            self.feedback.set("В буфере нет текста. Скопируйте значение в Ozon Seller.")
            return
        try:
            if field == "client_id":
                SellerCredentials(value, "test")
                self.client_id.set(value)
                self.feedback.set("Client ID вставлен.")
            else:
                SellerCredentials("1", value)
                self.key.set(value)
                self.feedback.set("API-ключ вставлен.")
        except SellerPriceError as exc:
            self.feedback.set(str(exc))

    def _connect(self) -> None:
        self.feedback.set("")
        try:
            self.monitor.connect(self.client_id.get(), self.key.get(), self.auto.get())
        except (OSError, SellerPriceError, sqlite3.Error) as exc:
            self.feedback.set(str(exc) if isinstance(exc, SellerPriceError) else "Не удалось сохранить настройки подключения.")

    def _disconnect(self) -> None:
        self.feedback.set("")
        try:
            self.monitor.disconnect()
        except (OSError, sqlite3.Error):
            self.feedback.set("Не удалось удалить ключ Ozon.")
        else:
            self.key.set("")

    def render(self) -> None:
        waiting = self.monitor.pending is not None
        for control in (self.connect_button, self.paste_client_button, self.paste_key_button, self.auto_check):
            control.configure(state="disabled" if waiting else "normal")
        self.disconnect_button.configure(state="disabled" if waiting or not self.monitor.credentials else "normal")

    def destroy(self) -> None:
        self.key.set("")
        self.monitor.dialog = None
        super().destroy()


def _local_time(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone().strftime("%d.%m.%Y %H:%M")

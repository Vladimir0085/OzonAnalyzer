from __future__ import annotations

import queue
import re
import sqlite3
import sys
import threading
import tkinter as tk
from datetime import date, datetime
from tkinter import ttk

from .api_key_expiry import (
    expiry_status, forget_key_info, load_key_info, parse_issue_date, save_key_info,
)
from .demand_schedule import ScheduleBusy, lock, schedule_home
from .price_monitor_storage import journal_price_result, last_price_account, save_snapshots, unconfirmed_site_articles
from .seller_credentials import forget_credentials, load_credentials, save_credentials
from .seller_prices import PriceSyncResult, SellerCredentials, SellerPriceClient, SellerPriceError


_INVISIBLE = "\ufeff\u200b\u200c\u200d\u200e\u200f\u2060\u202a\u202b\u202c\u202d\u202e"
_WRAPPERS = "\"'“”„«»[](){}<>"


def clean_clipboard_value(field: str, value: str) -> str:
    """Убрать случайные кавычки, переносы и точку, попавшие при копировании значения."""
    text = value.strip().strip(_INVISIBLE).strip()
    text = text.strip(_WRAPPERS).strip()
    if field == "client_id":
        text = re.sub(r"\s+", "", text)
        return text.rstrip(".,;:")
    # Ключ Ozon — UUID; пробелы/переносы и оконная пунктуация не являются его частью.
    text = re.sub(r"[\s" + _INVISIBLE + r"]+", "", text)
    return text.strip(_WRAPPERS).rstrip(".,;:")


class PriceMonitor:
    def __init__(self, app):
        self.app = app
        self.dialog = None
        self.on_change = None
        self.credentials = None
        self.key_issued_on = None
        self.status = tk.StringVar(master=app, value="Подключите кабинет Ozon Seller.")
        self.queue_job = self.activity = None
        self.pending = None
        self.results = queue.Queue()
        try:
            self.credentials = load_credentials()
            if self.credentials:
                self.status.set("Кабинет подключён. Можно обновить цены.")
                info = load_key_info(self.app.db)
                if info and info["client_id"] == self.credentials.client_id:
                    self.key_issued_on = info["issued_on"]
        except (OSError, ValueError, KeyError, TypeError):
            self.status.set("Не удалось прочитать сохранённый ключ Ozon. Скопируйте его заново из Ozon Seller.")
        app.bind("<Destroy>", self._on_destroy, add="+")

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

    def connect(self, client_id: str, key: str, issued_on: str | None = None) -> None:
        if self.pending or getattr(getattr(self.app, "seller_sync_panel", None), "busy", False):
            return
        old = self.credentials
        if not key and self.credentials and self.credentials.client_id == client_id:
            key = self.credentials.api_key
        credentials = SellerCredentials(client_id, key)
        same_key = bool(old) and old.client_id == credentials.client_id and old.api_key == credentials.api_key
        # Новый/заменённый ключ считаем выпущенным сегодня. Для уже
        # сохранённого старого ключа дату не выдумываем: её можно ввести в
        # поле даты (тогда срок сохранится) либо отдельной кнопкой ниже.
        # Повторное «Сохранить и проверить» с той же датой не сбрасывает
        # отметку о сегодняшнем уведомлении.
        issued = None
        if not same_key:
            issued = date.today()
        elif issued_on and str(issued_on).strip():
            candidate = parse_issue_date(issued_on, today=date.today())
            if candidate.isoformat() != self.key_issued_on:
                issued = candidate
        save_credentials(credentials)
        self.credentials = credentials
        if issued is not None:
            save_key_info(self.app.db, client_id, issued, today=date.today())
            self.key_issued_on = issued.isoformat()
        if self.dialog:
            self.dialog.key.set("")
            self.dialog.issue_date.set(self.key_issued_on or "")
            self.dialog.render_expiry()
        self.refresh()

    def save_key_issue_date(self, value: str) -> None:
        if not self.credentials:
            raise ValueError("Сначала подключите кабинет Ozon Seller.")
        issued = parse_issue_date(value, today=date.today())
        save_key_info(self.app.db, self.credentials.client_id, issued, today=date.today())
        self.key_issued_on = issued.isoformat()
        if self.dialog:
            self.dialog.issue_date.set(self.key_issued_on)
            self.dialog.render_expiry()

    def disconnect(self) -> None:
        if self.pending or getattr(getattr(self.app, "seller_sync_panel", None), "busy", False):
            return
        forget_credentials()
        self.app.seller_sync_panel.scheduler.disconnected()
        self.credentials = None
        forget_key_info(self.app.db)
        self.key_issued_on = None
        if self.dialog:
            self.dialog.issue_date.set("")
        self.status.set("Кабинет отключён. Сохранённый журнал остался в базе.")
        self._render()

    def refresh(self) -> bool:
        if self.pending or not self.credentials:
            return False
        if getattr(getattr(self.app, "seller_sync_panel", None), "busy", False):
            self.status.set("Обновление Ozon уже выполняется. Дождитесь его окончания и повторите проверку цен.")
            return False
        activity = lock(schedule_home() / "activity.lock")
        try:
            activity.__enter__()
        except ScheduleBusy:
            self.status.set("Уже идёт обновление Ozon. Сохранённое подключение используется для следующей проверки.")
            return False
        self.activity = activity
        database, credentials = self.app.db, self.credentials
        self.pending = database, credentials
        self.status.set("Получаем цены и товарный отчёт Ozon…")
        self._render()

        def fetch() -> None:
            try:
                result = SellerPriceClient(credentials, journal_db=database).sync()
            except SellerPriceError as exc:
                self.results.put(str(exc))
            except Exception:
                self.results.put("Не удалось обработать ответ Ozon.")
            else:
                self.results.put(result)

        threading.Thread(target=fetch, daemon=True).start()
        self.queue_job = self.app.after(200, self._finish)
        return True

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
            journal_price_result(database, credentials.client_id, error=self.status.get(), status="cancelled")
        elif isinstance(result, PriceSyncResult):
            try:
                added, changed = save_snapshots(database, credentials.client_id, result.snapshots)
                unconfirmed = unconfirmed_site_articles(
                    database, credentials.client_id, result.snapshots[0].prices,
                )
            except sqlite3.Error:
                self.status.set("Цены получены, но сохранить журнал не удалось.")
                journal_price_result(database, credentials.client_id, error=self.status.get())
            else:
                journal_price_result(database, credentials.client_id, result)
                count = len(result.snapshots[0].prices)
                if not count:
                    self.status.set("Ozon не вернул цены в рублях. Последние сохранённые цены оставлены.")
                else:
                    check = _local_time(result.snapshots[0].observed_at)
                    detail = f"Цена продавца: {count} арт. · Первых наблюдений: {added} · Изменений: {changed}."
                    if result.site_error:
                        text = f"Частично обновлено {check} · {detail} Цена сайта не обновилась: {result.site_error}"
                    elif len(result.snapshots) > 1:
                        site_count = len(result.snapshots[1].prices)
                        if not site_count:
                            text = f"Частично обновлено {check} · {detail} В отчёте нет доступных цен на сайте."
                        elif unconfirmed:
                            text = (f"Частично обновлено {check} · {detail} Товарный отчёт не подтвердил "
                                    f"новую цену сайта после изменения ПЦ для {len(unconfirmed)} арт. "
                                    "Старые значения скрыты в лестнице.")
                        else:
                            text = f"Проверено {check} · {detail} Цена сайта: {site_count} арт."
                    else:
                        text = f"Частично обновлено {check} · {detail} Цена сайта не получена."
                    self.status.set(text)
        else:
            self.status.set(result)
            journal_price_result(database, credentials.client_id, error=result)
        self._release_activity()
        self._render()

    def _render(self) -> None:
        if self.dialog:
            self.dialog.render()
        if self.on_change:
            self.on_change()

    def _release_activity(self):
        if self.activity is not None:
            self.activity.__exit__(None, None, None)
            self.activity = None

    def _on_destroy(self, event) -> None:
        if event.widget is not self.app:
            return
        self._release_activity()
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
        self.issue_date = tk.StringVar(master=self, value=monitor.key_issued_on or "")
        self.expiry_hint = tk.StringVar(master=self)
        self.client_field, self.paste_client_button = self._clipboard_field(
            form, 1, "Client ID", self.client_id, "client_id",
        )
        self.key_field, self.paste_key_button = self._clipboard_field(
            form, 2, "API-ключ", self.key, "key", show="*",
        )
        ttk.Label(form, text="Дата выпуска API-ключа:").grid(row=3, column=0, sticky="w")
        ttk.Entry(form, textvariable=self.issue_date, width=16).grid(
            row=3, column=1, sticky="w", padx=8, pady=3,
        )
        self.save_date_button = ttk.Button(form, text="Сохранить дату", command=self._save_issue_date)
        self.save_date_button.grid(row=3, column=2, sticky="ew", pady=3)
        ttk.Label(form, textvariable=self.expiry_hint, style="Muted.TLabel", wraplength=520).grid(
            row=4, column=0, columnspan=3, sticky="w",
        )
        hint = ("Сохранённый ключ повторно вставлять не нужно."
                if sys.platform == "win32" else "На этой системе ключ хранится до выхода из программы.")
        ttk.Label(form, text=hint, style="Muted.TLabel").grid(
            row=5, column=0, columnspan=3, sticky="w",
        )

        ttk.Label(form, text="Автообновление цен и заказов: Настройки → Расписание…", style="Muted.TLabel").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(8,0))
        self.feedback = tk.StringVar(master=self)
        ttk.Label(form, textvariable=self.feedback, wraplength=470).grid(
            row=7, column=0, columnspan=3, sticky="w",
        )
        ttk.Label(form, textvariable=monitor.status, wraplength=470).grid(
            row=8, column=0, columnspan=3, sticky="w", pady=8,
        )

        actions = ttk.Frame(form)
        actions.grid(row=9, column=0, columnspan=3, sticky="w")
        self.connect_button = ttk.Button(actions, text="Сохранить и проверить", command=self._connect)
        self.connect_button.pack(side="left", padx=(0, 8))
        self.disconnect_button = ttk.Button(actions, text="Отключить", command=self._disconnect)
        self.disconnect_button.pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="Закрыть", command=self.destroy).pack(side="left")
        self.render()

    def _clipboard_field(self, parent, row, label, variable, field, *, show=""):
        ttk.Label(parent, text=label + ":").grid(row=row, column=0, sticky="w")
        entry = ttk.Entry(parent, textvariable=variable, state="normal", show=show, width=30)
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
            value = clean_clipboard_value(field, self.clipboard_get())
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
            self.monitor.connect(self.client_id.get(), self.key.get(), self.issue_date.get().strip() or None)
        except ValueError as exc:
            self.feedback.set(str(exc))
        except (OSError, SellerPriceError, sqlite3.Error) as exc:
            self.feedback.set(str(exc) if isinstance(exc, SellerPriceError) else "Не удалось сохранить настройки подключения.")

    def _save_issue_date(self) -> None:
        self.feedback.set("")
        try:
            self.monitor.save_key_issue_date(self.issue_date.get())
        except ValueError as exc:
            self.feedback.set(str(exc))
            return
        except (OSError, sqlite3.Error):
            self.feedback.set("Не удалось сохранить дату выпуска ключа.")
            return
        self.feedback.set("Дата выпуска ключа сохранена. Уведомление Windows появится за 7 дней до окончания срока.")

    def _disconnect(self) -> None:
        self.feedback.set("")
        try:
            self.monitor.disconnect()
        except (OSError, sqlite3.Error):
            self.feedback.set("Не удалось удалить ключ Ozon.")
        else:
            self.key.set("")
            self.issue_date.set("")

    def render(self) -> None:
        waiting = self.monitor.pending is not None
        for control in (self.connect_button, self.paste_client_button, self.paste_key_button, self.save_date_button):
            control.configure(state="disabled" if waiting else "normal")
        self.disconnect_button.configure(state="disabled" if waiting or not self.monitor.credentials else "normal")
        self.render_expiry()

    def render_expiry(self) -> None:
        if not self.monitor.credentials:
            self.expiry_hint.set("Ключ не подключён. После подключения укажите дату его выпуска — срок действия 90 дней.")
            return
        if not self.monitor.key_issued_on:
            self.expiry_hint.set("Дата выпуска не указана. Укажите её в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД, чтобы получать уведомление за 7 дней.")
            return
        try:
            status = expiry_status(self.monitor.key_issued_on, today=date.today())
        except ValueError:
            self.expiry_hint.set("Дата выпуска указана неверно. Исправьте её в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД.")
            return
        until = status.expires_on.strftime("%d.%m.%Y")
        if status.days_left > 0:
            self.expiry_hint.set(f"Ключ действует 90 дней — до {until}. Осталось {status.days_left} дн. За 7 дней до окончания ОА покажет уведомление Windows.")
        elif status.days_left == 0:
            self.expiry_hint.set(f"Сегодня последний день срока API-ключа — {until}. Обновите ключ в кабинете Ozon.")
        else:
            self.expiry_hint.set(f"Срок API-ключа истёк {until} ({-status.days_left} дн. назад). Обновите ключ в кабинете Ozon.")

    def destroy(self) -> None:
        self.key.set("")
        self.monitor.dialog = None
        super().destroy()


def _local_time(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone().strftime("%d.%m.%Y %H:%M")

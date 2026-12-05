from __future__ import annotations

import queue
import threading
import tkinter as tk
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import messagebox, ttk

from .seller_prices import SellerPriceError
from .seller_reports import REPORT_NAMES, SellerReportSnapshot, SellerReportsClient, save_snapshot


class SellerReportsDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.results: queue.Queue[tuple[SellerReportSnapshot | None, str, str]] = queue.Queue()
        self.poll_job = None
        self.saved_folder: Path | None = None
        self.pending = False
        self.title("Скачать отчёт из Ozon")
        self.transient(app)
        self.resizable(False, False)
        self.bind("<Escape>", lambda _event: self.destroy())

        form = ttk.Frame(self, padding=14)
        form.grid(sticky="nsew")
        ttk.Label(form, text="Отчёт:").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.kind = tk.StringVar(master=self, value=REPORT_NAMES["accruals"])
        self.kind_box = ttk.Combobox(
            form, textvariable=self.kind, state="readonly", values=tuple(REPORT_NAMES.values()), width=30,
        )
        self.kind_box.grid(row=0, column=1, sticky="w")
        ttk.Label(form, text="Дата (ДД.ММ.ГГГГ):").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=8)
        yesterday = _today_moscow() - timedelta(days=1)
        self.day = tk.StringVar(master=self, value=yesterday.strftime("%d.%m.%Y"))
        self.day_entry = ttk.Entry(form, textvariable=self.day, width=15)
        self.day_entry.grid(row=1, column=1, sticky="w")

        ttk.Label(form, text=(
            "Заказы сохраняются в CSV, начисления и выкупы — в JSON. "
            "Повторная загрузка обновляет файл за выбранный день. "
            "Для заказов границы дня берём по Москве. Раздел «Обзор» не меняется."
        ), wraplength=470, justify="left", style="Muted.TLabel").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(0, 8),
        )
        self.status = tk.StringVar(master=self, value="Для первой сверки выберите завершённый день.")
        ttk.Label(form, textvariable=self.status, wraplength=470, justify="left").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(0, 10),
        )
        actions = ttk.Frame(form)
        actions.grid(row=4, column=0, columnspan=2, sticky="w")
        self.download_button = ttk.Button(actions, text="Скачать отчёт", command=self._start, style="Accent.TButton")
        self.download_button.pack(side="left", padx=(0, 8))
        self.open_button = ttk.Button(actions, text="Открыть папку", command=self._open_folder, state="disabled")
        self.open_button.pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="Закрыть", command=self.destroy).pack(side="left")

    def _start(self) -> None:
        if self.pending:
            return
        monitor = getattr(self.app, "price_monitor", None)
        credentials = monitor.credentials if monitor else None
        if credentials is None:
            self.status.set("Подключите Ozon в разделе «Справочник себестоимости → Предельные цены».")
            return
        try:
            day = datetime.strptime(self.day.get().strip(), "%d.%m.%Y").date()
            if day > _today_moscow():
                raise ValueError
        except ValueError:
            self.status.set("Укажите дату в формате ДД.ММ.ГГГГ. День не должен быть в будущем.")
            return
        kind = next((key for key, label in REPORT_NAMES.items() if label == self.kind.get()), None)
        if kind is None:
            return
        self.pending = True
        self.download_button.configure(state="disabled")
        self.kind_box.configure(state="disabled")
        self.day_entry.configure(state="disabled")
        self.status.set("Запрашиваем полный отчёт Ozon…")
        root = Path(self.app.service.paths["exports"])

        def fetch() -> None:
            try:
                report = SellerReportsClient(credentials).fetch_report(kind, day)
            except SellerPriceError as exc:
                self.results.put((None, str(exc), credentials.client_id))
            except Exception:
                self.results.put((None, "Не удалось обработать ответ Ozon.", credentials.client_id))
            else:
                self.results.put((report, "", credentials.client_id))

        threading.Thread(target=fetch, daemon=True).start()
        self.poll_job = self.after(200, self._finish, root)

    def _finish(self, root: Path) -> None:
        self.poll_job = None
        try:
            report, error, client_id = self.results.get_nowait()
        except queue.Empty:
            self.poll_job = self.after(200, self._finish, root)
            return
        self.pending = False
        self.download_button.configure(state="normal")
        self.kind_box.configure(state="readonly")
        self.day_entry.configure(state="normal")
        if report is None:
            self.status.set(error + " Последняя сохранённая версия не изменена.")
            return
        try:
            file, replaced = save_snapshot(root, client_id, report)
        except (OSError, ValueError):
            self.status.set("Отчёт получен, но записать файл не удалось. Проверьте папку экспорта.")
            return
        self.saved_folder = file.parent
        self.open_button.configure(state="normal")
        verb = "Обновлён" if replaced else "Сохранён"
        self.status.set(f"{verb}: {file.name} · {report.day:%d.%m.%Y} · Записей: {report.rows}")

    def _open_folder(self) -> None:
        if self.saved_folder is None:
            return
        from .ui import _open_path

        try:
            _open_path(self.saved_folder)
        except OSError:
            messagebox.showinfo("Папка отчёта", str(self.saved_folder), parent=self)

    def destroy(self) -> None:
        if self.poll_job is not None:
            self.after_cancel(self.poll_job)
            self.poll_job = None
        super().destroy()


def _today_moscow():
    return datetime.now(timezone(timedelta(hours=3))).date()

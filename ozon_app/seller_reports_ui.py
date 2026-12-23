from __future__ import annotations

import queue
import threading
import tkinter as tk
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

from .seller_accrual_period import AccrualPeriodResult, download_accrual_period, fetch_report_with_retry
from .demand_schedule import ScheduleBusy, lock, schedule_home
from .seller_prices import SellerPriceError
from .seller_reports import REPORT_NAMES, SellerReportSnapshot, SellerReportsClient, ozon_today, save_snapshot


from .marketplace_journal import OZON_API, record


class SellerReportsDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.results: queue.Queue[tuple[str, object]] = queue.Queue()
        self.cancelled = threading.Event()
        self.poll_job = None
        self.saved_folder: Path | None = None
        self.pending = False
        self.title("Скачать отчёт из Ozon")
        self.transient(app)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.bind("<Escape>", lambda _event: self._request_close())

        form = ttk.Frame(self, padding=14)
        form.grid(sticky="nsew")
        ttk.Label(form, text="Отчёт:").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.kind = tk.StringVar(master=self, value=REPORT_NAMES["accruals"])
        self.kind_box = ttk.Combobox(
            form, textvariable=self.kind, state="readonly", values=tuple(REPORT_NAMES.values()), width=30,
        )
        self.kind_box.grid(row=0, column=1, sticky="w")
        self.auto = tk.BooleanVar(master=self, value=True)
        self.auto_check = ttk.Checkbutton(
            form, text="Весь текущий месяц и пропуски прошлого", variable=self.auto,
        )
        self.auto_check.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(form, text="Дата (ДД.ММ.ГГГГ):").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=8)
        yesterday = ozon_today() - timedelta(days=1)
        self.day = tk.StringVar(master=self, value=yesterday.strftime("%d.%m.%Y"))
        self.day_entry = ttk.Entry(form, textvariable=self.day, width=15)
        self.day_entry.grid(row=2, column=1, sticky="w")

        self.hint = tk.StringVar(master=self)
        ttk.Label(form, textvariable=self.hint, wraplength=470, justify="left", style="Muted.TLabel").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(0, 8),
        )
        self.status = tk.StringVar(master=self)
        ttk.Label(form, textvariable=self.status, wraplength=470, justify="left").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(0, 10),
        )
        actions = ttk.Frame(form)
        actions.grid(row=5, column=0, columnspan=2, sticky="w")
        self.download_button = ttk.Button(actions, text="Скачать отчёт", command=self._start, style="Accent.TButton")
        self.download_button.pack(side="left", padx=(0, 8))
        self.open_button = ttk.Button(actions, text="Открыть папку", command=self._open_folder, state="disabled")
        self.open_button.pack(side="left", padx=(0, 8))
        self.close_button = ttk.Button(actions, text="Закрыть", command=self._request_close)
        self.close_button.pack(side="left")
        self.auto.trace_add("write", self._refresh_mode)
        self.kind.trace_add("write", self._refresh_mode)
        self._refresh_mode()

    def _refresh_mode(self, *_args) -> None:
        accruals = self.kind.get() == REPORT_NAMES["accruals"]
        auto = accruals and self.auto.get()
        self.kind_box.configure(state="disabled" if self.pending else "readonly")
        self.auto_check.configure(state="normal" if accruals and not self.pending else "disabled")
        self.day_entry.configure(state="disabled" if auto or self.pending else "normal")
        self.download_button.configure(state="disabled" if self.pending else "normal")
        self.close_button.configure(text="Остановить" if self.pending else "Закрыть")
        if auto:
            today = ozon_today()
            self.hint.set(f"Начисления по Москве: {today.replace(day=1):%d.%m.%Y} — {today:%d.%m.%Y}. "
                          "Здесь только скачивание файлов. Для расчёта и обновления истории используйте «Настройки → Обновить отчёты».")
        else:
            self.hint.set("Заказы сохраняются в CSV, начисления и выкупы — в JSON. "
                          "Повтор заменяет файл выбранного дня. Для заказов границы дня берём по Москве.")

    def _start(self) -> None:
        if self.pending:
            return
        if getattr(getattr(self.app, "seller_sync_panel", None), "busy", False):
            self.status.set("Дождитесь общего обновления Ozon во вкладке «Настройки».")
            return
        monitor = getattr(self.app, "price_monitor", None)
        credentials = monitor.credentials if monitor else None
        if credentials is None:
            self.status.set("Подключите Ozon во вкладке «Настройки».")
            return
        kind = next((key for key, label in REPORT_NAMES.items() if label == self.kind.get()), None)
        if kind is None:
            return
        today = ozon_today()
        automatic = kind == "accruals" and self.auto.get()
        day = today
        if not automatic:
            try:
                day = datetime.strptime(self.day.get().strip(), "%d.%m.%Y").date()
                if day > today:
                    raise ValueError
            except ValueError:
                self.status.set("Укажите дату в формате ДД.ММ.ГГГГ. День не должен быть в будущем.")
                return

        self.pending = True
        self.report_db = self.app.db
        self.report_label = REPORT_NAMES[kind]
        self.report_scope = "Загрузка периода." if automatic else f"Отчёт за {day:%d.%m.%Y}."
        record(self.report_db, OZON_API, self.report_label, "started", self.report_scope)
        self.cancelled.clear()
        self._refresh_mode()
        self.status.set("Проверяем даты для загрузки…" if automatic else "Запрашиваем полный отчёт Ozon…")
        root = Path(self.app.service.paths["exports"])

        def progress(day, done, total) -> None:
            self.results.put(("progress", f"Начисления за {day:%d.%m.%Y} · Сохранено дней: {done} из {total}."))

        def waiting(day, seconds) -> None:
            self.results.put(("progress", f"Повторим запрос Ozon за {day:%d.%m.%Y} через {seconds} сек."))

        def fetch() -> None:
            try:
                with lock(schedule_home() / "activity.lock"):
                    client = SellerReportsClient(credentials, journal_db=self.report_db)
                    if automatic:
                        result = download_accrual_period(
                            client, root, credentials.client_id, today,
                            progress=progress, waiting=waiting, cancelled=self.cancelled.is_set,
                            journal_db=self.report_db,
                        )
                        self.results.put(("period", result))
                    else:
                        report = fetch_report_with_retry(client, kind, day, waiting=waiting, cancelled=self.cancelled.is_set)
                        self.results.put(("single", (report, credentials.client_id)))
            except ScheduleBusy:
                self.results.put(("error", "Уже идёт обновление Ozon."))
            except SellerPriceError as exc:
                self.results.put(("error", str(exc)))
            except OSError:
                self.results.put(("error", "Не удалось прочитать или записать отчёт в папке экспорта."))
            except Exception:
                self.results.put(("error", "Не удалось обработать ответ Ozon."))

        threading.Thread(target=fetch, daemon=True).start()
        self.poll_job = self.after(200, self._finish, root)

    def _finish(self, root: Path) -> None:
        self.poll_job = None
        while True:
            try:
                event, payload = self.results.get_nowait()
            except queue.Empty:
                self.poll_job = self.after(200, self._finish, root)
                return
            if event != "progress":
                break
            if not self.cancelled.is_set():
                self.status.set(payload)

        self.pending = False
        self._refresh_mode()
        if event == "period":
            self._show_period(payload)
        elif self.cancelled.is_set():
            self.status.set("Загрузка остановлена. Сохранённый файл не изменён.")
            record(self.report_db, OZON_API, self.report_label, "cancelled", self.report_scope, (self.status.get(),))
        elif event == "error":
            self.status.set(payload + " Последняя сохранённая версия не изменена.")
            record(self.report_db, OZON_API, self.report_label, "failed", self.report_scope, (payload,))
        else:
            report, client_id = payload
            self._save_single(root, client_id, report)

    def _save_single(self, root: Path, client_id: str, report: SellerReportSnapshot) -> None:
        try:
            file, replaced = save_snapshot(root, client_id, report)
        except (OSError, ValueError):
            self.status.set("Отчёт получен, но записать файл не удалось. Проверьте папку экспорта.")
            record(self.report_db, OZON_API, self.report_label, "failed", self.report_scope, (self.status.get(),))
            return
        self.saved_folder = file.parent
        self.open_button.configure(state="normal")
        verb = "Обновлён" if replaced else "Сохранён"
        self.status.set(f"{verb}: {file.name} · {report.day:%d.%m.%Y} · Записей: {report.rows}")
        record(self.report_db, OZON_API, self.report_label, "success" if report.rows else "empty",
               f"{report.day:%d.%m.%Y}: сохранён отчёт, строк — {report.rows}.")

    def _show_period(self, result: AccrualPeriodResult) -> None:
        self.saved_folder = result.folder
        self.open_button.configure(state="normal")
        plan = result.plan
        total = len(plan.days)
        prefix = f"Сохранено дней: {result.saved} из {total} · Записей: {result.rows}."
        if result.failed_on is not None:
            self.status.set(f"{prefix} Остановились на {result.failed_on:%d.%m.%Y}: {result.error} "
                            "Незавершённые даты проверим при следующей загрузке.")
        else:
            previous = len(plan.previous_missing)
            older = len(plan.older_missing)
            self.status.set(f"{prefix} Текущий месяц: {len(plan.current)}; "
                            f"пропуски прошлого месяца: {previous}; более ранние: {older}.")

    def _request_close(self) -> None:
        if self.pending:
            self.cancelled.set()
            self.status.set("Останавливаемся после текущего запроса…")
        else:
            self.destroy()

    def _open_folder(self) -> None:
        if self.saved_folder is None:
            return
        from .ui import _open_path

        try:
            _open_path(self.saved_folder)
        except OSError:
            messagebox.showinfo("Папка отчёта", str(self.saved_folder), parent=self)

    def destroy(self) -> None:
        self.cancelled.set()
        if self.poll_job is not None:
            self.after_cancel(self.poll_job)
            self.poll_job = None
        super().destroy()

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from . import price_freshness
from .marketplace_journal_ui import MarketplaceJournal
from .seller_buyout_completion import BACKGROUND_BUYOUTS_SETTING
from .seller_reports import account_folder, ozon_today
from .seller_sync import OzonSyncResult, refresh_financial_reports
from .demand_schedule import ScheduleBusy, lock
from .demand_worker import refresh_manual
from .schedule_ui import ScheduleController
from .ui import _open_path


_LABELS = {"demand": "Обновить цены и заказы", "finance": "Обновить отчёты"}
_PRICE_TIME_NOTE = (
    "Цены — только текущий срез на момент проверки: выбрать прошедший период для цен "
    "нельзя, история копится вперёд. Заказы считаются по московским суткам "
    "00:00:00.000–23:59:59.999; непроверенный день — не ноль заказов. "
    "Частота проверок — в «Расписание…» (по умолчанию каждые 180 минут)."
)


class SellerSyncPanel(ttk.LabelFrame):
    def __init__(self, app, monitor):
        super().__init__(app.settings_tab, text="Ozon Seller", padding=(12, 8))
        self.app, self.monitor = app, monitor
        self.busy = False
        self.stop_requested = threading.Event()
        self.events = queue.Queue()
        self.results = {}
        self.mode = None
        self.result_scope = None
        self.status = tk.StringVar(master=self, value="Начисления и выкупы обновляются по кнопке «Обновить отчёты».")
        self.freshness = tk.StringVar(master=self)
        self.columnconfigure(4, weight=1)
        self.connect = ttk.Button(self, text="Настроить API…", command=monitor.open)
        self.connect.grid(row=0, column=0, padx=(0, 6), sticky="w")
        self.update = ttk.Button(self, text=_LABELS["demand"], command=lambda: self.start("demand"), style="Accent.TButton")
        self.update.grid(row=0, column=1, padx=(0, 6), sticky="w")
        self.reports = ttk.Button(self, text=_LABELS["finance"], command=lambda: self.start("finance"))
        self.reports.grid(row=0, column=2, padx=(0, 6), sticky="w")
        self.details = ttk.Button(self, text="Результат…", state="disabled", command=self.show_result)
        self.details.grid(row=0, column=3, padx=(0, 6), sticky="w")
        self.open_folder = ttk.Button(self, text="Папка отчётов", command=self.show_folder)
        self.open_folder.grid(row=0, column=4, sticky="w")
        self.background_buyouts = tk.BooleanVar(master=self)
        self.background_check = ttk.Checkbutton(
            self, text="Догружать выкупы в фоне при обновлении отчётов", variable=self.background_buyouts, command=self.save_background_setting,
        )
        self.background_check.grid(row=3, column=0, columnspan=5, sticky="w", pady=(5, 0))
        ttk.Label(self, textvariable=monitor.status, wraplength=1020, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(4, 0))
        ttk.Label(self, textvariable=self.status, wraplength=1020).grid(
            row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))
        self.scheduler = ScheduleController(app, self, monitor)
        self.schedule_button = ttk.Button(self, text="Расписание…", command=self.scheduler.open)
        self.schedule_button.grid(row=4, column=0, sticky="w", pady=(5,0))
        ttk.Label(self, textvariable=self.scheduler.status, wraplength=760, style="Muted.TLabel").grid(
            row=4, column=1, columnspan=4, sticky="w", pady=(5,0))
        ttk.Label(self, textvariable=self.freshness, wraplength=1020).grid(
            row=5, column=0, columnspan=5, sticky="w", pady=(5, 0))
        self.time_note = ttk.Label(self, text=_PRICE_TIME_NOTE, wraplength=1020, style="Muted.TLabel")
        self.time_note.grid(row=6, column=0, columnspan=5, sticky="w", pady=(4, 0))
        ttk.Button(self, text="Журнал площадок…", command=lambda: MarketplaceJournal(self, self.app.db)).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(5, 0))
        self.render()

    def render(self):
        scope = (self.app.service, self.monitor.account_id)
        if self.result_scope != scope:
            self.results.clear()
            self.result_scope = scope
        self.background_buyouts.set(self.app.db.get_setting(BACKGROUND_BUYOUTS_SETTING, "1") == "1")
        self.background_check.configure(state="disabled" if self.busy else "normal")
        self.connect.configure(state="disabled" if self.busy else "normal")
        for mode, button in (("demand", self.update), ("finance", self.reports)):
            if self.busy and self.mode == mode:
                button.configure(text="Остановить обновление", command=self.stop,
                                 state="disabled" if self.stop_requested.is_set() else "normal")
            else:
                button.configure(text=_LABELS[mode], command=lambda m=mode: self.start(m),
                                 state="disabled" if self.busy or self.monitor.pending else "normal")
        self.details.configure(state="normal" if (self.results or self.scheduler.last_state.finished) and not self.busy else "disabled")
        self.refresh_freshness()

    def refresh_freshness(self) -> None:
        try:
            summary = price_freshness.latest_summary(self.app.db, self.monitor.account_id)
        except Exception:
            self.freshness.set("Не удалось прочитать контроль времени наших и конкурентных цен.")
            return
        if summary is None:
            self.freshness.set("Разница между нашими и конкурентными ценами появится после обновления цен и заказов.")
        else:
            self.freshness.set(summary.text)

    def save_background_setting(self):
        self.app.db.set_setting(BACKGROUND_BUYOUTS_SETTING, "1" if self.background_buyouts.get() else "0")

    def start(self, mode):
        if mode not in _LABELS or self.busy or self.monitor.pending:
            return
        if self.app.import_in_progress:
            self.status.set("Дождитесь окончания импорта отчётов из файлов.")
            return
        dialog = getattr(self.app, "_seller_reports_dialog", None)
        if dialog is not None and dialog.winfo_exists() and dialog.pending:
            self.status.set("Дождитесь скачивания отдельного отчёта.")
            return
        if not self.monitor.credentials:
            self.monitor.open()
            return
        credentials, service = self.monitor.credentials, self.app.service
        self.stop_requested.clear()
        self.busy = True
        self.mode = mode
        self.status.set("Получаем цены и заказы Ozon…" if mode == "demand" else "Получаем начисления и выкупы Ozon…")
        self.render()

        def work():
            try:
                def progress(value):
                    self.events.put(("progress", value))
                if mode == "demand":
                    result = refresh_manual(
                        self.scheduler.home, service, credentials, ozon_today(), progress, cancelled=self.stop_requested.is_set,
                        prices_ready=lambda value: self.events.put(("prices", value)),
                    )
                else:
                    with lock(self.scheduler.home / "activity.lock"):
                        result = refresh_financial_reports(
                            service, credentials, ozon_today(), progress,
                            lambda value: self.events.put(("history", value)), cancelled=self.stop_requested.is_set,
                        )
            except ScheduleBusy:
                result = OzonSyncResult(errors=["Уже идёт обновление Ozon. Дождитесь его завершения."])
            except Exception:
                result = OzonSyncResult(errors=["Не удалось обновить данные Ozon. Проверьте хранилище и подключение."])
            self.events.put(("finish", result))

        threading.Thread(target=work, daemon=True).start()
        self.after(150, self.poll, service)

    def stop(self):
        if self.busy:
            self.stop_requested.set()
            self.status.set("Останавливаем обновление. Уже скачанные данные сохранены.")
            self.render()

    def poll(self, service):
        while True:
            try:
                event, payload = self.events.get_nowait()
            except queue.Empty:
                self.after(150, self.poll, service)
                return
            if event == "progress":
                if not self.stop_requested.is_set():
                    self.status.set(payload)
            elif event == "prices" and service is self.app.service:
                self.monitor.status.set(payload)
                self.monitor._render()
            elif event == "history" and service is self.app.service and payload:
                # Retain explicitly selected periods when their last day moves after a refresh.
                for new_id, replaced in payload:
                    if self.app.overview_run_ids.intersection(replaced):
                        self.app.overview_run_ids.difference_update(replaced)
                        self.app.overview_run_ids.add(new_id)
                if not self.app.overview_selection_explicit:
                    self.app.current_run_id = payload[0][0]
                else:
                    for new_id, replaced in payload:
                        if self.app.current_run_id in replaced:
                            self.app.current_run_id = new_id
                self.app.refresh_all()
            elif event == "finish":
                self.busy = False
                self.results[self.mode] = payload
                if service is self.app.service:
                    if payload.prices:
                        self.monitor.status.set(payload.prices)
                    self.monitor._render()
                    window = self.app.price_analysis_tab.order_window
                    if window is not None and window.winfo_exists():
                        window.sync_finished()
                if self.mode == "demand":
                    prefix = "Цены и заказы: " + ("обновление завершено не полностью." if payload.errors else "обновление завершено.")
                elif payload.checked_periods:
                    prefix = f"В «Истории отчётов» проверено периодов: {payload.checked_periods}."
                else:
                    prefix = "Новых расчётов в «Истории отчётов» нет."
                if payload.cancelled:
                    self.status.set("Обновление остановлено. Уже скачанные данные сохранены.")
                elif payload.incomplete:
                    self.status.set("Есть неполные отчёты. Добавьте Excel по выкупам или укажите, что их не было. «Результат…» — даты.")
                elif payload.completed_buyouts:
                    self.status.set("Выкупы догружены, отчёты пересчитаны. Подробности — в «Результат…».")
                else:
                    self.status.set(prefix + (f" Есть ошибки: {len(payload.errors)}. Откройте «Результат…»."
                                              if payload.errors else ""))
                self.render()
                return

    def show_result(self):
        lines = []
        for mode in ("demand", "finance"):
            result = self.results.get(mode)
            if result is None:
                continue
            lines.append("Цены и заказы" if mode == "demand" else "Финансовые отчёты")
            if result.prices:
                lines.append(result.prices)
            if mode == "finance":
                lines.append(f"Периодов в истории проверено: {result.checked_periods}.")
            lines.extend(result.progress)
            for run_id, days in result.incomplete.items():
                run = self.app.run_summary_by_id.get(run_id)
                if run and run.incomplete:
                    dates = ", ".join(day.strftime("%d.%m.%Y") for day in days)
                    lines.append(f"{run.report_name}: неполный. Выкупы не проверены за {dates}. "
                                 "Выберите «Уточнить выкупы…» в отчёте.")
            if result.cancelled:
                lines.append("Обновление остановлено.")
            if result.errors:
                lines.extend(("Требуют внимания:", *("• " + m for m in result.errors)))
            lines.append("")
        automatic = self.scheduler.last_state
        if automatic.finished and automatic.details:
            lines.extend(("Последняя проверка цен и заказов: " + automatic.message, *automatic.details))
        try:
            summary = price_freshness.latest_summary(self.app.db, self.monitor.account_id)
        except Exception:
            summary = None
        if summary is not None:
            lines.extend(("Контроль времени цен:", summary.text))
        if lines:
            messagebox.showinfo("Последние обновления Ozon", "\n".join(lines).strip(), parent=self)

    def buyouts_resolved(self, previous_id, run_id, remaining):
        result = self.results.get("finance")
        if result is not None:
            result.incomplete.pop(previous_id, None)
            if remaining:
                result.incomplete[run_id] = remaining
        if remaining:
            self.status.set("Отчёт обновлён, но часть дат по выкупам ещё не подтверждена.")
        elif not result or not result.incomplete:
            self.status.set("Выкупы уточнены. Отчёт пересчитан.")

    def show_folder(self):
        account = self.monitor.account_id
        if not account:
            self.status.set("Сначала подключите кабинет Ozon.")
            return
        try:
            path = account_folder(Path(self.app.service.paths["exports"]), account)
            path.mkdir(parents=True, exist_ok=True)
            _open_path(path)
        except (OSError, ValueError):
            self.status.set("Не удалось открыть папку отчётов Ozon.")

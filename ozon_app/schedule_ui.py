"""Schedule controls in Settings. Only the scheduler worker calls the automatic sync."""
from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import replace
from datetime import datetime
from tkinter import ttk

from . import windows_schedule as windows
from .demand_schedule import Plan, State, bind, parse_times, read_json, schedule_home, target, write_json
from .demand_worker import tick


def _stamp(value):
    return datetime.fromtimestamp(value).strftime("%d.%m %H:%M") if value else "—"


def _active(profile):
    return bool(profile and profile["plan"]["enabled"] and profile["plan"]["background"])


class ScheduleController:
    def __init__(self, app, panel, monitor):
        self.app, self.panel, self.monitor = app, panel, monitor
        self.home = schedule_home()
        self.status = tk.StringVar(master=panel, value="Расписание цен и заказов: нужен подключённый кабинет Ozon.")
        self.dialog = self.after_job = None
        self.closed = threading.Event()
        self.events = queue.Queue()
        self.registering = self.foreground = False
        self.scope = self.last_seen = None
        self.os_error = ""
        self.last_state = State()
        # Automatic installation is for the Windows distribution. Source/tests can opt in via Settings.
        self.packaged = sys.platform == "win32" and getattr(sys, "frozen", False)
        panel.bind("<Destroy>", self.destroyed, add="+")
        self.after_job = panel.after(700, self.poll)

    def defaults(self):
        return Plan(background=sys.platform == "win32")

    def profile(self):
        return read_json(self.home / "schedule.json")

    def open(self):
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        try:
            profile = self.profile()
            plan = Plan(**profile["plan"]) if profile else self.defaults()
            self.dialog = ScheduleDialog(self, plan)
        except (ValueError, KeyError, TypeError, OSError):
            self.status.set("Не удалось прочитать настройки расписания.")

    def save(self, plan, *, only_bind=False):
        if not self.monitor.credentials:
            raise ValueError("Сначала подключите кабинет кнопкой «Настроить API…».")
        if self.registering:
            raise ValueError("Дождитесь сохранения предыдущего расписания.")
        account, root = self.monitor.credentials.client_id, self.app.service.paths["root"]
        old = self.profile()
        new = bind(plan, account, root, windows.command_id())
        # Opening the same build must not move existing slots or reset outstanding retries.
        if (old and old.get("target") == new["target"] and Plan(**old["plan"]) == plan
                and old.get("executable") == new["executable"]):
            new = old
        else:
            write_json(self.home / "schedule.json", new)
        if self.scope != (self.app.service, account):
            self.last_seen, self.last_state = None, State()
        self.scope = (self.app.service, account)
        if sys.platform == "win32" and not only_bind:
            self._registration(new, old)
        return new

    def _registration(self, new, old):
        previous = read_json(self.home / "windows.json")
        if not _active(new) and not (_active(old) or previous.get("registered") or previous.get("error")):
            self.os_error = ""
            return
        self.registering = True
        self.os_error = ""
        home, events = self.home, self.events
        def apply():
            error = ""
            try:
                if _active(new):
                    windows.install(home)
                else:
                    windows.remove(home)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                error = str(exc)[:360]
            try:
                write_json(home / "windows.json", dict(registered=_active(new) and not error, error=error))
            except OSError:
                error = error or "Не удалось записать результат в настройки."
            events.put(("registration", (new["revision"], error)))
        threading.Thread(target=apply, daemon=False).start()

    def disconnected(self):
        old = self.profile()
        if old:
            # Even if the OS task cannot be removed, it will no longer do any work.
            new = bind(replace(Plan(**old["plan"]), enabled=False), old["target"][0], old["target"][1], windows.command_id())
            write_json(self.home / "schedule.json", new)
            if sys.platform == "win32" and not self.registering:
                self._registration(new, old)
        self.scope = None

    def _poll(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "registration":
                self.registering = False
                revision, error = value
                current = self.profile()
                if current and current.get("revision") != revision:
                    self._registration(current, {"plan": {"enabled": True, "background": True}})
                else:
                    self.os_error = error
            else:
                self.foreground = False
                if value:
                    self.os_error = value
        credentials, service = self.monitor.credentials, self.app.service
        if not credentials:
            self.scope = None
            self.status.set("Расписание: для обновления подключите кабинет Ozon.")
            return
        scope = (service, credentials.client_id)
        profile = self.profile()
        if self.scope != scope and not self.registering:
            self.last_seen = None
            self.os_error = ""
            if self.packaged or profile:
                plan = Plan(**profile["plan"]) if profile else self.defaults()
                profile = self.save(plan, only_bind=not self.packaged and not profile)
            self.scope = scope
        if not profile or profile.get("target") != target(credentials.client_id, service.paths["root"]):
            self.status.set("Расписание не настроено. Нажмите «Расписание…».")
            return
        plan = Plan(**profile["plan"])
        state = State.read(self.home, profile)
        self.last_state = state
        if state.finished != self.last_seen:
            first, self.last_seen = self.last_seen is None, state.finished
            if state.finished and not first:
                self.app._refresh_ozon_controls()
                window = self.app.price_analysis_tab.order_window
                if window is not None and window.winfo_exists():
                    window.sync_finished()
        if self.registering:
            self.status.set("Сохраняем расписание в Планировщике Windows…")
            return
        if self.os_error:
            self.status.set("Расписание: " + self.os_error + " Откройте «Расписание…» и нажмите «Сохранить».")
            return
        if not plan.enabled:
            self.status.set("Автоматическое обновление цен и заказов выключено.")
            return
        state.arm(profile, plan)
        schedule = (f"каждые {plan.minutes // 60} ч" if plan.minutes % 60 == 0 else f"каждые {plan.minutes} мин"
                    ) if plan.mode == "interval" else ", ".join(plan.times)
        text = (f"Расписание: {schedule} · {'в фоне' if plan.background else 'при открытой ОА'}"
                f" · Успешно: {_stamp(state.success)} · Следующая проверка: {_stamp(state.retry or state.next)}")
        if state.running:
            text += " · Идёт проверка."
        elif state.failures:
            text += " · " + state.message
        if plan.background and not state.running:
            receipt = read_json(self.home / "worker.json")
            if receipt.get("executable") != windows.command_id() or time.time()-receipt.get("at", 0) > 120:
                text += " · Ожидаем запуска фонового процесса Windows."
        self.status.set(text)
        if (not plan.background and not self.foreground and not self.panel.busy and not self.monitor.pending
                and not self.app.import_in_progress and
                (state.running or state.session != windows.login_session() or time.time() >= (state.retry or state.next))):
            self.foreground = True
            def foreground():
                try:
                    tick(self.home, background=False, credentials=credentials, service=service, cancelled=self.closed.is_set)
                    error = ""
                except (OSError, ValueError, TypeError):
                    error = "Не удалось прочитать расписание или сохранить проверку."
                self.events.put(("foreground", error))
            threading.Thread(target=foreground, daemon=True).start()

    def poll(self):
        self.after_job = None
        if self.closed.is_set():
            return
        try:
            self._poll()
        except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
            self.status.set("Не удалось прочитать расписание. Проверьте доступ к хранилищу и настройки.")
        try:
            self.panel.refresh_freshness()
        except Exception:
            pass
        self.after_job = self.panel.after(4000, self.poll)

    def destroyed(self, event):
        if event.widget is self.panel:
            self.closed.set()
            if self.after_job is not None:
                self.panel.after_cancel(self.after_job)
                self.after_job = None


class ScheduleDialog(tk.Toplevel):
    def __init__(self, owner, plan):
        super().__init__(owner.panel)
        self.owner = owner
        self.title("Расписание цен и заказов Ozon")
        self.transient(owner.app)
        self.resizable(False, False)
        self.bind("<Escape>", lambda _e: self.destroy())
        f = ttk.Frame(self, padding=14)
        f.grid(sticky="nsew")
        self.enabled = tk.BooleanVar(self, plan.enabled)
        self.background = tk.BooleanVar(self, plan.background and sys.platform == "win32")
        self.startup = tk.BooleanVar(self, plan.startup)
        self.catch_up = tk.BooleanVar(self, plan.catch_up)
        self.mode = tk.StringVar(self, plan.mode)
        self.unit = tk.StringVar(self, "ч" if not plan.minutes % 60 else "мин")
        self.interval = tk.StringVar(self, str(plan.minutes//60 if self.unit.get() == "ч" else plan.minutes))
        self.times = tk.StringVar(self, ", ".join(plan.times))
        ttk.Checkbutton(f, text="Автоматически обновлять цены и заказы FBO/FBS", variable=self.enabled,
                        command=self.render).grid(row=0, column=0, columnspan=3, sticky="w")
        self.interval_mode = ttk.Radiobutton(f, text="Каждые", variable=self.mode, value="interval", command=self.render)
        self.interval_mode.grid(row=1, column=0, sticky="w", pady=6)
        self.amount = ttk.Spinbox(f, textvariable=self.interval, from_=1, to=10080, width=6)
        self.amount.grid(row=1, column=1, sticky="w", padx=(0, 5))
        self.units = ttk.Combobox(f, textvariable=self.unit, values=("ч","мин"), state="readonly", width=5)
        self.units.grid(row=1, column=2, sticky="w")
        self.clock_mode = ttk.Radiobutton(f, text="В указанное время", variable=self.mode, value="clock", command=self.render)
        self.clock_mode.grid(row=2, column=0, sticky="w")
        self.entry = ttk.Entry(f, textvariable=self.times, width=32)
        self.entry.grid(row=2, column=1, columnspan=2, sticky="w")
        offset = datetime.now().astimezone().strftime("%z")
        ttk.Label(f, text=f"По часам компьютера (UTC{offset[:3]}:{offset[3:]}). Например: 08:00, 14:00, 20:00.",
                  style="Muted.TLabel").grid(row=3, column=0, columnspan=3, sticky="w", pady=(3,8))
        self.background_check = ttk.Checkbutton(f, text="Обновлять при закрытой ОА", variable=self.background, command=self.render)
        self.startup_check = ttk.Checkbutton(f, text="Проверять при входе в Windows после включения компьютера",
                                             variable=self.startup)
        self.catch_check = ttk.Checkbutton(f, text="При пропуске выполнить одну проверку", variable=self.catch_up)
        for i, button in enumerate((self.background_check, self.startup_check, self.catch_check), 4):
            button.grid(row=i, column=0, columnspan=3, sticky="w", pady=2)
        ttk.Label(f, text="Мониторинг карточек запускается по этому же расписанию, если включён на вкладке «◉ Мониторинг».\nНачисления и выкупы — только по кнопке «Обновить отчёты».",
                  wraplength=480, style="Muted.TLabel").grid(row=7, column=0, columnspan=3, sticky="w", pady=(8,2))
        ttk.Label(f, textvariable=owner.status, wraplength=480).grid(row=8, column=0, columnspan=3, sticky="w")
        self.feedback = tk.StringVar(self)
        ttk.Label(f, textvariable=self.feedback, wraplength=480).grid(row=9, column=0, columnspan=3, sticky="w")
        actions = ttk.Frame(f)
        actions.grid(row=10, column=0, columnspan=3, sticky="e", pady=(8,0))
        ttk.Button(actions, text="Отмена", command=self.destroy).pack(side="left", padx=6)
        ttk.Button(actions, text="Сохранить", command=self.save, style="Accent.TButton").pack(side="left")
        self.render()

    def render(self):
        enabled = self.enabled.get()
        for b in (self.interval_mode, self.clock_mode, self.startup_check, self.catch_check):
            b.configure(state="normal" if enabled else "disabled")
        self.startup_check.configure(text="Проверять при входе в Windows после включения компьютера" if self.background.get()
                                     else "Проверять при первом открытии ОА после входа в систему")
        self.background_check.configure(state="normal" if enabled and sys.platform == "win32" else "disabled")
        self.amount.configure(state="normal" if enabled and self.mode.get()=="interval" else "disabled")
        self.units.configure(state="readonly" if enabled and self.mode.get()=="interval" else "disabled")
        self.entry.configure(state="normal" if enabled and self.mode.get()=="clock" else "disabled")

    def save(self):
        try:
            previous = self.owner.profile()
            old = Plan(**previous["plan"]) if previous else self.owner.defaults()
            minutes, times = old.minutes, old.times
            if self.enabled.get() and self.mode.get() == "interval":
                if not self.interval.get().strip().isdecimal():
                    raise ValueError("Укажите целое число часов или минут.")
                minutes = int(self.interval.get()) * (60 if self.unit.get()=="ч" else 1)
            elif self.enabled.get():
                times = parse_times(self.times.get())
            self.owner.save(Plan(self.enabled.get(), self.background.get(), self.startup.get(), self.catch_up.get(),
                                 self.mode.get(), minutes, times))
        except (ValueError, OSError) as exc:
            self.feedback.set(str(exc))
            return
        self.destroy()

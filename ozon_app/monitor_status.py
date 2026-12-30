"""Competition monitor status and a whitelisted diagnostic export."""
import json
import time
import tkinter as tk
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import monitor_health as health
from .competitor_stop import setting, RETRY_JOB, active_wb


def stamp(value):
    return datetime.fromtimestamp(value).strftime("%d.%m.%Y %H:%M:%S") if value else "—"


def daily_counts(con, now, since):
    # One result per product per local calendar day, across all attempts.
    rows = con.execute("""WITH daily AS (
        SELECT date(j.created,'unixepoch','localtime') day, json_extract(i.value,'$.product_id') pid,
               max(o.product_id IS NOT NULL) ok, max(c.result='unavailable') absent
        FROM browser_price_jobs j JOIN json_each(j.items) i
        LEFT JOIN browser_price_observations o ON o.run_id=j.run_id AND o.product_id=json_extract(i.value,'$.product_id')
        LEFT JOIN monitor_checks c ON c.job=j.id AND c.product=json_extract(i.value,'$.product_id')
        WHERE j.state IN ('done','partial','failed') AND j.created>=? AND j.created<=?
        AND (o.product_id IS NOT NULL OR (j.message NOT LIKE '%http_denied%' AND j.message NOT LIKE '%access_challenge%'))
        GROUP BY day,pid)
        SELECT day,sum(ok),count(*) FROM daily WHERE ok=1 OR ifnull(absent,0)=0 GROUP BY day""", (since,now)).fetchall()
    return [dict(day=r[0],successful=r[1],available=r[2]) for r in rows]


def observation(con, now):
    first = con.execute("SELECT min(started) FROM monitor_attempts").fetchone()[0]
    if not first:
        return {"summary":"Начнётся с первого задания","days":[]}
    start = datetime.fromtimestamp(first).date()
    end = start+timedelta(days=14)
    data = daily_counts(con,min(now,datetime.combine(end,datetime.min.time()).timestamp()-0.001),first)
    for day in data:
        day["target_met"] = 100*day["successful"] >= 99*day["available"]
    if not data:
        return {"summary":f"{start:%d.%m}–{end-timedelta(days=1):%d.%m} · нет завершённых проверок с доступом", "days":[]}
    n = sum(r["target_met"] for r in data)
    return {"summary":f"{start:%d.%m}–{end-timedelta(days=1):%d.%m} · цель 99% достигнута в {n} из {len(data)} дней с данными",
            "days":data,"days_without_results":14-len(data) if datetime.fromtimestamp(now).date() >= end else None}


def success_rates(con, now):
    rows = daily_counts(con,now,now-31*86400)
    rates = []
    for days in (7,30):
        today = datetime.fromtimestamp(now).date()
        data = [r for r in rows if (today-datetime.fromisoformat(r["day"]).date()).days < days]
        ok, total = sum(r["successful"] for r in data), sum(r["available"] for r in data)
        rates.append(f"{days} дней — " + (f"{100*ok/total:.1f}% ({ok}/{total})" if total else "нет данных"))
    return "     ".join(rates)


def export_log(db, path):
    with db.read() as con:
        jobs = [dict(r) for r in con.execute("""SELECT a.*, j.state, j.items
            FROM monitor_attempts a JOIN browser_price_jobs j ON j.id=a.job ORDER BY a.started DESC""")]
        cards = [dict(r) for r in con.execute("SELECT * FROM monitor_checks ORDER BY checked DESC")]
        period = observation(con,time.time())
        finished = {}
        for card in cards:
            if card["price"] or card["result"]=="unavailable":
                finished.setdefault(card["job"],set()).add(card["product"])
        for job in jobs:
            items = job.pop("items")
            done = finished.get(job["job"],set())
            job["remaining"] = [r["product_id"] for r in json.loads(items) if r["product_id"] not in done]
        events = [dict(r) for r in con.execute("""SELECT happened_at,source,operation,status,summary,reference
            FROM marketplace_events WHERE source IN ('Ozon · Chrome','WB · Chrome') ORDER BY id DESC""")]
    doc = dict(created_at=datetime.now().astimezone().isoformat(),time_unit="unix_seconds",
               price_unit="kopecks",observation=period,jobs=jobs,cards=cards,events=events)
    Path(path).write_text(json.dumps(doc, ensure_ascii=False, indent=2),encoding="utf-8")


class MonitorStatus(tk.Toplevel):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.title("Состояние мониторинга конкурентов")
        self.resizable(True, False)
        self.labels = {}
        panel = ttk.Frame(self, padding=14)
        panel.pack(fill="both",expand=True)
        for index, key in enumerate(("Ozon","Расширение","Прогресс","Результаты","Wildberries","Причина паузы",
                                     "Повтор","Последняя цена","Расписание","Успешность Ozon","Наблюдение 14 дней")):
            ttk.Label(panel,text=key).grid(row=index,column=0,sticky="nw",padx=(0,16),pady=4)
            label = ttk.Label(panel,wraplength=610)
            label.grid(row=index,column=1,sticky="w",pady=4)
            self.labels[key] = label
        ttk.Label(panel,text="За сутки каждый товар учитывается один раз. Известное отсутствие товара исключено.",
                  wraplength=700).grid(row=11,column=0,columnspan=2,sticky="w",pady=6)
        bar = ttk.Frame(panel)
        bar.grid(row=12,column=0,columnspan=2,sticky="ew",pady=6)
        with tab.app.db.read() as con:
            self.interval = tk.StringVar(self, value=str(health.interval(con)))
        ttk.Label(bar,text="Интервал между карточками Ozon, с (6–120)").pack(side="left")
        ttk.Spinbox(bar,from_=6,to=120,textvariable=self.interval,width=6).pack(side="left",padx=8)
        ttk.Button(bar,text="Сохранить интервал",command=self.save).pack(side="left")
        actions = ttk.Frame(panel)
        actions.grid(row=13,column=0,columnspan=2,sticky="ew",pady=5)
        self.resume = ttk.Button(actions,text="Проверить доступ и возобновить",command=tab.retry_access)
        self.resume.pack(side="left")
        self.stop = ttk.Button(actions,text="Остановить",command=tab.app.competitor_prices_tab.stop_check)
        self.stop.pack(side="left",padx=6)
        ttk.Button(actions,text="Экспорт диагностики…",command=self.export).pack(side="left")
        tools = ttk.Frame(panel)
        tools.grid(row=14,column=0,columnspan=2,sticky="ew",pady=4)
        self.manage = ttk.Button(tools,text="Расширения служебного Chrome…",command=self.open_chrome)
        self.manage.pack(side="left")
        self.restart = ttk.Button(tools,text="Перезапустить расширение",command=self.restart_extension)
        self.restart.pack(side="left",padx=6)
        self.refresh()

    def open_chrome(self):
        from .chrome_process import launch_automation_chrome
        if not health.request_open_extensions(self.tab.app.db, time.time()):
            return
        try:
            # Chrome ignores chrome:// URLs passed on a cold command line.
            # The paired extension receives a one-shot command on its first
            # claim and changes the visible tab to chrome://extensions/.
            launch_automation_chrome("about:blank")
        except (OSError, RuntimeError, ValueError) as exc:
            with self.tab.app.db.transaction() as con:
                con.execute("UPDATE settings SET value='' WHERE key=?", (health.OPEN_EXTENSIONS_UNTIL,))
            messagebox.showerror("Chrome",str(exc),parent=self)

    def restart_extension(self):
        if health.request_restart(self.tab.app.db,time.time()):
            self.restart.configure(state="disabled",text="Ожидаем ответа расширения…")

    def save(self):
        try:
            seconds = int(self.interval.get())
            if not 6 <= seconds <= 120:
                raise ValueError
        except ValueError:
            messagebox.showwarning("Интервал","Введите целое число от 6 до 120.",parent=self)
            return
        self.tab.app.db.set_setting(health.INTERVAL, str(seconds))
        messagebox.showinfo("Интервал","Сохранено для следующего задания.",parent=self)

    def export(self):
        path = filedialog.asksaveasfilename(parent=self,defaultextension=".json",
            initialfile="OA-monitor-"+datetime.now().strftime("%Y%m%d-%H%M%S")+".json")
        if path:
            try:
                export_log(self.tab.app.db, path)
            except OSError as exc:
                messagebox.showerror("Экспорт",str(exc),parent=self)

    def refresh(self):
        app = self.tab.app
        with app.db.read() as con:
            job = con.execute("""SELECT j.id, j.state, j.message, json_array_length(j.items) total,
                a.attempt,a.reason FROM browser_price_jobs j LEFT JOIN monitor_attempts a ON a.job=j.id
                ORDER BY j.created DESC LIMIT 1""").fetchone()
            wb = active_wb(con)
            idle = health.can_restart(con)
            supported = setting(con,"browser_supports_progress")=="1"
            connected = time.time()-float(setting(con,"browser_prices_last_connection") or 0)<150
            waiting = float(setting(con,health.RESTART_UNTIL) or 0)>time.time()
            self.manage.configure(state="normal" if idle else "disabled")
            self.restart.configure(state="normal" if idle and supported and connected and not waiting else "disabled",
                                   text="Ожидаем ответа расширения…" if waiting else "Перезапустить расширение")
            self.labels["Wildberries"].configure(text=(
                "Ожидаем запуска WB" if wb and wb.get("state")=="waiting" else
                f"Цен {wb.get('saved',0)} из {wb.get('total',0)} · Нет в наличии {wb.get('unavailable',0)} · Ошибок {len(wb.get('errors',[]))}"
                if wb else "Нет фонового сбора"))
            self.labels["Расширение"].configure(text=self.tab.access_status.get())
            reason = setting(con,health.REASON) or (job and job["reason"]) or "—"
            if job and job["state"] == "running" and setting(con,"browser_prices_probe_job") == job["id"]:
                reason = "Проверяем восстановление доступа"
            self.labels["Причина паузы"].configure(text=reason)
            until = float(setting(con,health.PAUSE,"0") or 0)
            retry = setting(con,RETRY_JOB)
            self.labels["Повтор"].configure(text="Требуется ваше участие" if setting(con,health.HOLD) else
                stamp(until) if retry and until>time.time() else "В очереди" if retry else "—")
            if job:
                count,ok,absent = con.execute("""SELECT count(*),count(price),sum(CASE WHEN result='unavailable' THEN 1 ELSE 0 END)
                    FROM monitor_checks WHERE job=?""",(job["id"],)).fetchone()
                absent = absent or 0
                self.labels["Ozon"].configure(text=job["message"] or ("Проверка выполняется" if job["state"]=="running" else "В очереди"))
                self.labels["Прогресс"].configure(text=f"Попытка {job['attempt'] or 1} · Обработано {count} из {job['total']}")
                if not count and job["state"] == "running":
                    self.labels["Прогресс"].configure(text=f"В очереди {job['total']}. Ждём данные от расширения.")
                self.labels["Результаты"].configure(text=f"Получено цен {ok} · Нет в наличии {absent} · Ошибок {count-ok-absent}")
            last = con.execute("SELECT max(checked_at) FROM browser_price_observations").fetchone()[0]
            recent = con.execute("SELECT max(checked) FROM monitor_checks WHERE price>0").fetchone()[0]
            self.labels["Последняя цена"].configure(text=stamp(max(datetime.fromisoformat(last).timestamp() if last else 0, recent or 0)))
            self.labels["Наблюдение 14 дней"].configure(text=observation(con,time.time())["summary"])
            self.labels["Успешность Ozon"].configure(text=success_rates(con,time.time()))
        self.labels["Расписание"].configure(text=app.seller_sync_panel.scheduler.status.get())
        self.resume.configure(state=self.tab.access_buttons[0]["state"])
        app.competitor_prices_tab._sync_actions()
        self.stop.configure(state=app.competitor_prices_tab.stop_button["state"])
        self.after(3000,self.refresh)

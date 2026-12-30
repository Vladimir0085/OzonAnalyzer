"""Read-only daily history and report reconciliation under Prices."""
from __future__ import annotations

import logging
from datetime import date, datetime
from tkinter import Canvas, StringVar, ttk

from .profit_forecast import compare, daily_archive, summarize
from .seller_reports import _MOSCOW, ozon_today

MODES = ("Сверка с отчётом", "Ежедневный архив", "Реконструкция по истории")
ALL = "Все артикулы"
REPORT_COLUMNS = (
    ("id", "Артикул", 110), ("name", "Товар", 190), ("period", "Отчёт", 104),
    ("units", "Шт.", 55), ("prediction", "Расчёт, %", 92), ("actual", "Факт, %", 90),
    ("gap", "Δ, п.п.", 80), ("money", "Δ, ₽", 92), ("status", "Сверка", 335),
)
ARCHIVE_COLUMNS = (
    ("day", "Прогноз на", 108), ("id", "Артикул", 108), ("name", "Товар", 187),
    ("price", "ПЦ, ₽", 75), ("average", "Средняя, ₽", 95), ("cost", "Себест., ₽", 88),
    ("profit", "Прибыль/шт., ₽", 118), ("rate", "Доход., %", 89),
    ("month", "База", 78), ("status", "Состояние", 250),
)


def number(v, *, sign=False):
    if v is None:
        return "—"
    return (f"{v:+,.2f}" if sign else f"{v:,.2f}").replace(",", " ").replace(".", ",")


def when(s):
    return datetime.fromisoformat(s).astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M")


def day_label(s):
    return date.fromisoformat(s).strftime("%d.%m.%Y")


class ForecastTab(ttk.Frame):
    def __init__(self, app):
        super().__init__(app.cost_catalog_tabs, padding=7)
        self.app = app
        self.columnconfigure(0, weight=1)
        self.rowconfigure(4, weight=1)
        self.mode = StringVar(self, MODES[0])
        self.article = StringVar(self, ALL)
        self.headline = StringVar(self)
        self.summary = StringVar(self)
        self.note = StringVar(self)
        self.detail = StringVar(self)
        self.rows = {}
        self.dates = {}
        self.chart_values = []
        bar = ttk.Frame(self)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        for option in MODES:
            ttk.Radiobutton(bar, text=option, value=option, variable=self.mode,
                            command=self.refresh).pack(side="left", padx=(0, 12))
        self.choose = ttk.Combobox(bar, textvariable=self.article, state="readonly", width=17)
        self.choose.pack(side="left", padx=6)
        self.choose.bind("<<ComboboxSelected>>", self.refresh)
        ttk.Button(bar, text="Обновить", command=self.refresh).pack(side="left")
        for idx, (var, style) in enumerate(((self.headline, "Section.TLabel"),
                                            (self.summary, "TLabel"), (self.note, "Muted.TLabel")), 1):
            lbl = ttk.Label(self, textvariable=var, style=style, wraplength=1000)
            lbl.grid(row=idx, column=0, sticky="ew", pady=(1, 4))
            lbl.bind("<Configure>", lambda event, w=lbl: w.configure(wraplength=max(320, event.width-10)))
        frame = ttk.Frame(self)
        frame.grid(row=4, column=0, sticky="nsew", pady=3)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(frame, show="headings", selectmode="browse", height=8)
        self.tree.grid(row=0, column=0, sticky="nsew")
        for orient, pos, stick, cmd in (("horizontal", (1, 0), "ew", self.tree.xview),
                                         ("vertical", (0, 1), "ns", self.tree.yview)):
            sb = ttk.Scrollbar(frame, orient=orient, command=cmd)
            sb.grid(row=pos[0], column=pos[1], sticky=stick)
            self.tree.configure(**{("x" if pos[0] else "y")+"scrollcommand": sb.set})
        self.tree.tag_configure("low", background="#74352f", foreground="#ffffff")
        self.tree.tag_configure("high", background="#215943", foreground="#ffffff")
        self.tree.bind("<<TreeviewSelect>>", self._selection)
        self.chart = Canvas(self, height=85, highlightthickness=0, background="#222930")
        self.chart.grid(row=5, column=0, sticky="ew", pady=(4, 3))
        self.chart.bind("<Configure>", self._draw)
        detail = ttk.Label(self, textvariable=self.detail, wraplength=940, justify="left")
        detail.grid(row=6, column=0, sticky="ew")
        detail.bind("<Configure>", lambda e: detail.configure(wraplength=max(300, e.width-10)))
        self.tree.bind("<Double-1>", self._show_details)
        self.tree.bind("<Return>", self._show_details)
        self.bind("<Map>", self.refresh)

    def _show_details(self, _event=None):
        from tkinter import Toplevel, Text
        selected = self.tree.selection()
        if not selected or selected[0] not in self.rows:
            return
        win = Toplevel(self)
        win.title("Основание расчёта")
        win.transient(self.winfo_toplevel())
        box = Text(win, wrap="word", width=88, height=18, padx=12, pady=10)
        scroll = ttk.Scrollbar(win, command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        box.pack(fill="both", expand=True)
        box.insert("end", self.rows[selected[0]][0])
        box.configure(state="disabled")
        win.bind("<Escape>", lambda _: win.destroy())

    def _insert(self, values, text, series, tag=""):
        iid = self.tree.insert("", "end", values=values, tags=(tag,) if tag else ())
        self.rows[iid] = (text, series)

    def refresh(self, _event=None):
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.chart_values = []
        self._draw()
        for var in (self.headline, self.summary, self.detail, self.note):
            var.set("")
        archive = self.mode.get() == MODES[1]
        cols = ARCHIVE_COLUMNS if archive else REPORT_COLUMNS
        self.tree.configure(columns=[k for k, _, _ in cols])
        for key, title, width in cols:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=42, stretch=key in {"name", "status"},
                             anchor="w" if key in {"id","name","status","period","month","day"} else "e")
        try:
            monitor = getattr(self.app, "price_monitor", None)
            client = getattr(monitor, "account_id", None)
            if not client:
                self.headline.set("Для накопления прогнозов подключите кабинет Ozon Seller.")
                return
            db = self.app.db
            with db.read() as con:
                self.dates = {r["id"]: f'{r["period_start"]} — {r["period_end"]}'
                              for r in con.execute("SELECT id,period_start,period_end FROM runs")}
                self.history = daily_archive(con, client)
            if archive:
                self._archive()
            else:
                self._compare(db, client)
            if self.rows:
                self.tree.selection_set(next(iter(self.rows)))
                self._selection()
        except ValueError as exc:
            self.headline.set(str(exc))
        except Exception:
            logging.getLogger(__name__).exception("Сверка прогноза")
            self.headline.set("Не удалось прочитать данные. Обновите вкладку после завершения импорта.")

    def _filter(self, articles):
        values = [ALL, *sorted(set(articles))]
        self.choose.configure(values=values)
        if self.article.get() not in values:
            self.article.set(ALL)
        return self.article.get()

    def _archive(self):
        selected = self._filter(a for day, a in self.history)
        rows = [r for (_, a), r in self.history.items() if selected in (a, ALL)]
        self.note.set("Последний успешный расчёт за день, время по Москве. "
                      "База — последний закрытый календарный месяц. Двойной щелчок откроет подробности.")
        if not rows:
            self.headline.set("Архив начнётся с получения цен продавца. Прогноз сохраняется на следующий день.")
            return
        latest = rows[-1]["target_day"]
        recent = [r for r in rows if r["target_day"] == latest]
        self.headline.set(f"На {day_label(latest)} рассчитано {sum(not r['reason'] for r in recent)} "
                          f"из {len(recent)} полученных цен")
        dates = {r["target_day"] for r in rows}
        gap = (max(ozon_today(),date.fromisoformat(latest))-date.fromisoformat(min(dates))).days+1-len(dates)
        self.summary.set(f"Дней в архиве {len(dates)}  ·  Дней без снимка {gap}  ·  "
                         f"Последний расчёт {when(max(r['captured_at'] for r in rows))} МСК")
        series = {}
        for r in rows:
            if r["unit_cost"]:
                day = date.fromisoformat(r["target_day"])
                series.setdefault(r["article"], []).append((day, 100*r["unit_profit"]/r["unit_cost"]))
        for r in sorted(rows, key=lambda x: x["target_day"], reverse=True):
            rate = 100*r["unit_profit"]/r["unit_cost"] if r["unit_cost"] else None
            month = r["source_start"][:7] if r["source_start"] else "—"
            info = (f'{r["article"]} · на {day_label(r["target_day"])} · ПЦ подтверждена {when(r["confirmed_at"])} МСК'
                    f' · рассчитано {when(r["captured_at"])} МСК · ОА {r["model"]}\n'
                    f'База {month} · {r["reason"] or "Возвраты и отмены учтены в расходах базового месяца."}')
            self._insert((day_label(r["target_day"]), r["article"], r["name"], number(r["price_kopecks"]/100),
                          number(r["average"]), number(r["unit_cost"]), number(r["unit_profit"]),
                          number(rate), month, r["reason"] or "Сохранён"), info, series.get(r["article"], []))

    def _compare(self, db, client):
        ids = self.app._active_report_run_ids()
        retro = self.mode.get() == MODES[2]
        if not ids:
            self.headline.set("Загрузите или выберите отчёт. Ежедневный архив доступен отдельно.")
            return
        data = compare(db, client, ids, reconstructed=retro)
        selected = self._filter(r.article for r in data)
        items = [r for r in data if selected in (ALL,r.article)]
        totals = summarize(items)
        label = "Реконструкция" if retro else "Сохранённые прогнозы"
        if totals.matched:
            gap = totals.actual_rate - totals.predicted_rate
            self.headline.set(f"{label}  ·  Расчёт {number(totals.predicted_rate)}%     Факт {number(totals.actual_rate)}%"
                              f"     Δ {number(gap, sign=True)} п.п.     {number(totals.difference, sign=True)} ₽")
        else:
            self.headline.set(f"{label}  ·  Пока нет полностью сопоставимых продаж")
        coverage = f"{100*totals.cost/totals.all_cost:.1f}%".replace(".", ",") if totals.all_cost else "—"
        self.summary.set(f"Сопоставлено {totals.units:g} из {totals.all_units:g} шт.  ·  "
                         f"Покрытие себестоимости {coverage}  ·  "
                         f"Средняя абсолютная ошибка {number(totals.mae)} п.п.  ·  "
                         f"Прибыль {number(totals.predicted)} / {number(totals.actual)} ₽")
        first = min((d for d,a in self.history), default="")
        intro = ("Восстановлено по прошлым ценам, отдельно от сохранённых прогнозов. " if retro else
                 f"Архив с {day_label(first)}. " if first else "Нет снимков. Для старых отчётов доступна реконструкция. ")
        self.note.set(intro + "Δ = факт − расчёт на проданном количестве. Итоги только по сопоставленным строкам. "
                      "Двойной щелчок — даты заказов и цены.")
        for r in sorted(items, key=lambda x: (x.gap is None, x.gap or 0, x.article)):
            delta = None if r.expected is None else r.actual-r.expected
            period = self.dates.get(r.run_id, "")
            info = f"{r.article} · {period} · {r.reason or 'Сопоставлено по дате принятия заказа'}\n"
            info += (f"Прибыль по расчёту {number(r.expected)} ₽, факт {number(r.actual)} ₽. "
                     f"Себестоимость по расчёту {number(r.expected_cost)} ₽, факт {number(r.cost)} ₽.\n")
            info += "\n".join(r.detail)
            self._insert((r.article, r.name, period, f"{r.units:g}", number(r.expected_rate),
                          number(r.actual_rate), number(r.gap, sign=True), number(delta, sign=True),
                          r.reason or "Сопоставлено"), info, (r.expected_rate, r.actual_rate),
                         "low" if (r.gap or 0)<0 else "high" if (r.gap or 0)>0 else "")
        self.tree.column("period", width=185)

    def _selection(self, _event=None):
        iid = next(iter(self.tree.selection()), None)
        if iid in self.rows:
            text, self.chart_values = self.rows[iid]
            self.detail.set("  ".join(text.splitlines()[:2]))
            self._draw()

    def _draw(self, _event=None):
        c = self.chart
        c.delete("all")
        width = max(c.winfo_width(),360)
        values = self.chart_values
        if not values:
            c.create_text(15,40,anchor="w",fill="#ccd5df",text="Нет сопоставимых данных для графика")
            return
        if isinstance(values, tuple):
            nums = [v for v in values if v is not None] + [0.]
            low, high = min(nums),max(nums)
            scale = (width-230)/max(high-low,0.01)
            zero = 92-low*scale
            for i,(label,v,color) in enumerate(zip(("Расчёт","Факт"),values,("#58b6f1","#66d0ab"))):
                y = i*35+24
                c.create_text(12,y,text=label,fill="white",anchor="w")
                if v is not None:
                    c.create_rectangle(zero,y-7,zero+v*scale,y+7,fill=color,outline="")
                c.create_text(width-12,y,text=number(v)+"%" if v is not None else "—",anchor="e",fill="white")
            c.create_line(zero,9,zero,74,fill="#bac4d0")
            return
        first, last = values[0][0], values[-1][0]
        low, high = min(v for _,v in values),max(v for _,v in values)
        c.create_text(10,13,anchor="w",fill="white",
                      text=f"Доходность по прогнозу    {first:%d.%m.%Y} — {last:%d.%m.%Y}     "
                           f"от {number(low)}% до {number(high)}%")
        prev = None
        for day, value in values:
            x = 15 + (width-30)*(day-first).days/max(1,(last-first).days)
            y = 51 if high==low else 73-41*(value-low)/(high-low)
            if prev and (day-prev[0]).days==1:
                c.create_line(prev[1],prev[2],x,y,fill="#58b6f1",width=2)
            c.create_oval(x-3,y-3,x+3,y+3,fill="#58b6f1",outline="")
            prev = (day,x,y)

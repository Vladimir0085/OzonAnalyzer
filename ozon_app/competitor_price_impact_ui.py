from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .competitor_price_impact import MIN_ALIGNED_DAYS, MIN_DAYS_PER_BUCKET, analyze_competitor_impact


def money(kopecks: float | None) -> str:
    return "—" if kopecks is None else f"{kopecks / 100:,.2f} ₽".replace(",", " ")


class CompetitorImpactWindow(tk.Toplevel):
    """Отчёт «цена конкурента → наши заказы»: только описательная оценка."""

    def __init__(self, app, articles: set[str] | None = None):
        super().__init__(app)
        self.app = app
        self.account = app.price_monitor.account_id
        self.title("Влияние цены конкурента на наши заказы")
        self.geometry("1380x660")
        self.minsize(1000, 520)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self.records = []
        ttk.Label(
            self, style="Section.TLabel", text="Цена конкурента и наши заказы",
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(12, 2))
        self.note = tk.StringVar(master=self)
        ttk.Label(
            self, textvariable=self.note, style="Muted.TLabel", wraplength=1280, justify="left",
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(2, 6))
        self.tree = app._create_tree(
            self,
            ["article", "name", "days", "cheaper", "status", "cheap_orders", "other_orders",
             "lost_units", "lost_revenue", "lost_profit"],
            ["Артикул", "Товар", "Дней с данными", "Дней дешевле", "Оценка",
             "Заказов/день, конкурент дешевле", "Заказов/день, не дешевле",
             "Потеря, шт./день", "Недополученная выручка/день", "Прибыль/день"],
            row=2, widths=[105, 240, 95, 95, 160, 165, 160, 115, 180, 150], height=14,
        )
        self.detail = tk.StringVar(master=self)
        ttk.Label(
            self, textvariable=self.detail, wraplength=1300, justify="left", style="Muted.TLabel",
        ).grid(row=3, column=0, sticky="ew", padx=14, pady=(6, 4))
        ttk.Button(self, text="Обновить", command=self.load).grid(row=4, column=0, sticky="w", padx=14, pady=(2, 10))
        self.tree.bind("<<TreeviewSelect>>", self._selected)
        self.articles = set(articles or ())
        self.load()

    def load(self) -> None:
        self.records = [r for r in analyze_competitor_impact(self.app.db, self.account)
                        if not self.articles or r.article in self.articles]
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(self.records):
            self.tree.insert("", "end", iid=str(i), values=(
                r.article, r.name, r.aligned_days, r.cheaper_days,
                "достаточно данных" if r.sufficient else "недостаточно данных",
                f"{r.cheaper_avg:.2f}" if r.cheaper_avg is not None else "—",
                f"{r.other_avg:.2f}" if r.other_avg is not None else "—",
                f"{r.lost_units_per_day:.2f}" if r.sufficient else "—",
                money(r.lost_revenue_per_day_kopecks) if r.sufficient else "—",
                money(r.lost_profit_per_day_kopecks) if r.sufficient else "—",
            ))
        ready = sum(r.sufficient for r in self.records)
        self.note.set(
            "Только наблюдаемая связь, не доказательство причинности. Учитывайте сезонность, акции, "
            "рекламу, наличие и доставку. Для оценки нужно не менее "
            f"{MIN_ALIGNED_DAYS} закрытых совпавших дней и по {MIN_DAYS_PER_BUCKET} дня в каждой группе; "
            "при нехватке данных потери не рассчитываются. "
            f"Товаров в отчёте: {len(self.records)}, достаточно данных: {ready}."
        )
        self.detail.set("Выберите строку, чтобы увидеть причину оценки и пояснение по прибыли.")
        if not self.records:
            self.detail.set("Нет сопоставимых данных: нужны закрытые дни заказов, наши цены и подтверждённые цены конкурентов.")

    def _selected(self, _event=None) -> None:
        chosen = self.tree.selection()
        if not chosen:
            return
        r = self.records[int(chosen[0])]
        parts = [r.reason]
        if r.sufficient:
            parts.append(
                f"В дни, когда конкурент дешевле, в среднем {r.cheaper_avg:.2f} шт./день; "
                f"когда не дешевле — {r.other_avg:.2f} шт./день."
            )
            parts.append("Оценка потерь — разница средних, а не доказанная причина.")
            if r.lost_profit_per_day_kopecks is None:
                parts.append("Прибыль не оценена: в справочнике не указана себестоимость.")
        else:
            parts.append("Численные потери намеренно не рассчитываются до накопления истории.")
        if r.days:
            parts.append("Последние дни: " + "; ".join(
                f"{d.day:%d.%m}: наш {d.our_kopecks / 100:.2f} ₽, конкурент от {d.competitor_min_kopecks / 100:.2f} ₽, "
                f"разница {d.gap_percent:+.1f}%, заказов {d.orders} шт."
                for d in r.days[-5:]
            ))
        self.detail.set("\n".join(parts))

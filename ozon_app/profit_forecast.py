"""Frozen next-day estimates for seller prices, shared by the UI and the headless worker."""
from __future__ import annotations

import json
import logging
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from math import isclose, isfinite

from . import __version__
from .calculator import calculate_scenario
from .database import Database, _MANUAL_CEILING_PRICE, _row_to_product_result
from .marketplace_journal import OZON_API, record_in
from .seller_reports import _MOSCOW

# No foreign key to a run. Replacing/deleting the source report must not alter a forecast.
SCHEMA = """
CREATE TABLE IF NOT EXISTS profit_forecasts (
    client TEXT NOT NULL, article TEXT NOT NULL, name TEXT NOT NULL,
    target_day TEXT NOT NULL, captured_at TEXT NOT NULL, confirmed_at TEXT NOT NULL,
    price_kopecks INTEGER NOT NULL, model TEXT NOT NULL, source_id INTEGER,
    source_start TEXT, source_end TEXT, unit_cost REAL, average REAL,
    unit_profit REAL, inputs TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY(client, article, confirmed_at)
);
CREATE INDEX IF NOT EXISTS profit_forecasts_by_day
    ON profit_forecasts(client, target_day, article, captured_at);
"""
DAY = timedelta(days=1)
OPERATION = "Прогноз доходности"


def _now():
    return datetime.now(timezone.utc)


def _scope(con, client):
    owners = Database._api_accounts_by_run(con)
    # As in AnalysisPrices, a manual report cannot safely span two monitored shops.
    accounts = {row[0] for row in con.execute(
        "SELECT DISTINCT client_id FROM ozon_price_observations WHERE kind='seller'")}
    accounts.update(owners.values())
    single = not (accounts - {client})
    return lambda rid: owners.get(rid, client if single else None) == client


def _sources(con, client):
    allowed = _scope(con, client)
    for row in con.execute("""SELECT id,period_start,period_end,created_at,tax_rate FROM runs
            WHERE status='Готов' AND period_start IS NOT NULL AND period_end IS NOT NULL
            ORDER BY period_end DESC,id DESC"""):
        if not allowed(row["id"]):
            continue
        end = date.fromisoformat(row["period_end"])
        if (row["period_start"] == end.replace(day=1).isoformat()
                and end.day == monthrange(end.year, end.month)[1]):
            yield row


def _products(con, source):
    if source is None:
        return {}
    return {row["article"]: _row_to_product_result(row) for row in con.execute(f"""
        SELECT p.*, {_MANUAL_CEILING_PRICE} AS manual_ceiling_price
        FROM product_results p JOIN runs r ON r.id=p.run_id WHERE p.run_id=?""", (source["id"],))}


@dataclass(frozen=True)
class Estimate:
    price: float
    cost: float | None = None
    average: float | None = None
    profit: float | None = None
    reason: str = ""

    @property
    def rate(self):
        return 100 * self.profit / self.cost if self.cost and self.profit is not None else None


def estimate(product, price, tax):
    if product is None:
        return Estimate(price, reason="В базовом отчёте нет товара")
    if not (isfinite(price) and price > 0):
        return Estimate(price, reason="Нет цены продавца")
    if not (product.units > 0 and (product.average_price() or 0) > 0):
        return Estimate(price, reason="Нет продаж в базовом месяце")
    if not (product.ceiling_price and product.ceiling_price > 0):
        return Estimate(price, reason="Нет ПЦ в базовом месяце")
    cost = product.total_cost
    if not (isfinite(cost) and cost > 0):
        return Estimate(price, reason="Нет себестоимости")
    average = product.average_price() / product.ceiling_price * price
    # Same signed historical charges (including returns/cancellations) as Overview.
    result = calculate_scenario(product, tax, average)
    net = result.net_profit_per_unit
    if net is None or not isfinite(net) or not isfinite(average) or average <= 0:
        return Estimate(price, reason="Проверьте начисления")
    return Estimate(price, cost, average, net)


def _inputs(product, tax):
    if product is None:
        return "{}"
    fields = ("units", "material_cost", "labor_cost", "revenue_no_points", "points",
              "partner_programs", "commission", "financial_result", "ceiling_price",
              "processing", "delivery", "logistics", "reverse_logistics", "returns_cancels",
              "acquiring", "stars", "packaging", "compensation", "other")
    data = {key: getattr(product, key) for key in fields}
    data["tax_rate"] = tax
    return json.dumps({k: v if v is not None and isfinite(v) else None for k, v in data.items()})


def _archive(con, client, prices, now):
    today = now.astimezone(_MOSCOW).date()
    tomorrow = (today + DAY).isoformat()
    captured = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
    confirmed = {}
    for article, (kopecks, stamp) in prices.items():
        at = datetime.fromisoformat(stamp)
        if at.tzinfo and at <= now and at.astimezone(_MOSCOW).date() == today:
            confirmed[article] = kopecks, at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if not confirmed:
        return
    source = next((row for row in _sources(con, client) if row["period_end"] < today.isoformat()), None)
    products = _products(con, source)
    tax = source["tax_rate"] if source else None
    details = []
    good = 0
    for article, (kopecks, stamp) in sorted(confirmed.items()):
        product = products.get(article)
        item = (estimate(product, kopecks / 100, tax) if source else
                Estimate(kopecks / 100, reason="Нет завершённого месячного отчёта кабинета"))
        added = con.execute("""INSERT INTO profit_forecasts
            (client,article,name,target_day,captured_at,confirmed_at,price_kopecks,model,
             source_id,source_start,source_end,unit_cost,average,unit_profit,inputs,reason)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(client,article,confirmed_at) DO NOTHING""",
            (client, article, product.name if product else article, tomorrow, captured, stamp,
             kopecks, __version__, source and source["id"], source and source["period_start"],
             source and source["period_end"], item.cost, item.average, item.profit,
             _inputs(product, tax), item.reason)).rowcount
        if added:
            good += int(not item.reason)
            reason = item.reason or f"{item.rate:.2f}% при ПЦ {item.price:.2f} ₽"
            details.append(f"{article} · {reason}")
    if details:
        status = "success" if good == len(details) else "partial" if good else "skipped"
        record_in(con, OZON_API, OPERATION, status,
                  f"На {(today + DAY):%d.%m.%Y} рассчитано {good} из {len(details)} полученных цен.",
                  details)


def archive_safely(con, client, prices):
    """Share the price transaction. Failure must never prevent the usual price save."""
    con.execute("SAVEPOINT forecast_archive")
    try:
        _archive(con, client, prices, _now())
    except Exception:
        con.execute("ROLLBACK TO forecast_archive")
        logging.getLogger(__name__).exception("Не удалось сохранить прогноз доходности")
        try:
            record_in(con, OZON_API, OPERATION, "failed",
                      "Не записан прогноз доходности. Проверьте доступность базы и отчёт за прошлый месяц.")
        except Exception:
            logging.getLogger(__name__).exception("Не удалось записать событие")
    finally:
        con.execute("RELEASE forecast_archive")


def seed_today(db, client):
    """First activation may use today's real confirmations. Never backdate an estimate."""
    if not client:
        return
    with db.transaction() as con:
        prices = {row["article"]: (row["price_kopecks"], row["confirmed_at"]) for row in con.execute("""
            SELECT p.* FROM ozon_price_observations p
            WHERE p.client_id=? AND p.kind='seller' AND p.id IN (
              SELECT max(id) FROM ozon_price_observations WHERE client_id=? AND kind='seller' GROUP BY article)
            AND NOT EXISTS (SELECT 1 FROM profit_forecasts WHERE client=? LIMIT 1)""",
            (client, client, client))}
        if prices:
            archive_safely(con, client, prices)


def daily_archive(con, client, start=None, end=None):
    """One latest valid forecast per SKU and target day, retaining intraday originals."""
    args = [client]
    sql = "SELECT * FROM profit_forecasts WHERE client=?"
    if start:
        sql += " AND target_day>=?"
        args.append(start)
    if end:
        sql += " AND target_day<=?"
        args.append(end)
    daily = {}
    for row in con.execute(sql + " ORDER BY target_day,article,captured_at,confirmed_at", args):
        key = (row["target_day"], row["article"])
        if not row["reason"] or key not in daily or daily[key]["reason"]:
            daily[key] = row
    return daily


def _frozen(daily, day, article):
    row = daily.get((day, article))
    if not row:
        return None
    return Estimate(row["price_kopecks"] / 100, row["unit_cost"], row["average"],
                    row["unit_profit"], row["reason"])


def _reconstruction(con, client):
    # For diagnostic use only. Join real price confirmations, never interpolate missed days.
    history = {}
    for row in con.execute("""
        SELECT article,price_kopecks,observed_at AS stamp,id FROM ozon_price_observations
          WHERE client_id=? AND kind='seller'
        UNION SELECT article,price_kopecks,confirmed_at,id FROM ozon_price_observations
          WHERE client_id=? AND kind='seller'
        UNION SELECT p.article,p.price_kopecks,c.checked_at,p.id
          FROM ozon_price_confirmations c JOIN ozon_price_observations p ON c.observation_id=p.id
          WHERE p.client_id=? AND p.kind='seller'
        ORDER BY stamp,id""", (client, client, client)):
        stamp = datetime.fromisoformat(row["stamp"])
        if stamp.tzinfo:
            key = ((stamp.astimezone(_MOSCOW).date() + DAY).isoformat(), row["article"])
            if key not in history or stamp >= history[key][0]:
                history[key] = (stamp, row["price_kopecks"] / 100)
    sources = list(_sources(con, client))
    # runs.created_at defaults to SQLite CURRENT_TIMESTAMP (UTC).
    def available(row, stamp):
        created = datetime.fromisoformat(row["created_at"])
        return (created if created.tzinfo else created.replace(tzinfo=timezone.utc)) <= stamp
    cache = {}

    def resolve(day, article):
        check = history.get((day, article))
        if not check:
            return None
        stamp, price = check
        previous = (date.fromisoformat(day) - DAY).isoformat()
        source = next((s for s in sources if s["period_end"] < previous
                       and available(s, stamp)), None)
        if not source:
            return Estimate(price, reason="Тогда не было закрытого месяца")
        if source["id"] not in cache:
            cache[source["id"]] = _products(con, source)
        return estimate(cache[source["id"]].get(article), price, source["tax_rate"])
    return resolve

@dataclass(frozen=True)
class Match:
    run_id: int
    article: str
    name: str
    units: float
    cost: float
    actual: float
    expected_cost: float | None = None
    expected: float | None = None
    reason: str = ""
    detail: tuple[str, ...] = ()

    @property
    def actual_rate(self):
        return self.actual * 100 / self.cost if self.cost > 0 else None

    @property
    def expected_rate(self):
        return self.expected * 100 / self.expected_cost if self.expected_cost else None

    @property
    def gap(self):
        if self.expected_rate is not None:
            return self.actual_rate - self.expected_rate
        return None


@dataclass(frozen=True)
class Totals:
    matched: int
    count: int
    units: float
    all_units: float
    cost: float
    all_cost: float
    predicted_rate: float | None = None
    actual_rate: float | None = None
    difference: float | None = None
    mae: float | None = None
    predicted: float | None = None
    actual: float | None = None


def summarize(rows):
    matched = [r for r in rows if r.expected is not None]
    cost = sum(r.cost for r in matched)
    basic = (len(matched), len(rows), sum(r.units for r in matched),
             sum(max(0, r.units) for r in rows), cost, sum(max(0, r.cost) for r in rows))
    if not cost:
        return Totals(*basic)
    predicted = sum(r.expected for r in matched)
    actual = sum(r.actual for r in matched)
    return Totals(*basic, predicted * 100 / sum(r.expected_cost for r in matched),
                  actual * 100 / cost, actual - predicted,
                  sum(r.cost * abs(r.gap) for r in matched) / cost, predicted, actual)


def _shipments(con, run_id):
    # A financial order_day can actually be the delivery date. Use the order register.
    groups = defaultdict(list)
    for row in con.execute("""SELECT s.article,s.shipment_id,s.quantity,s.price,
           min(l.lo) lo,max(l.hi) hi,min(l.qty) qty,count(l.sku) matches,
           min(l.client) owner
           FROM ceiling_price_shipments s
           LEFT JOIN ozon_order_lines l ON s.shipment_id=l.posting AND s.article=l.article
           WHERE s.run_id=? GROUP BY s.rowid""", (run_id,)):
        groups[row["article"]].append(row)
    return groups


def _match(run_id, r, tax, group, client, resolve, blocked):
    base = (run_id, r.article, r.name, r.units, r.cost_sold, r.net_profit(tax))
    if blocked:
        return Match(*base, reason=blocked)
    if r.units <= 0 or r.cost_sold <= 0:
        return Match(*base, reason="Нет продаж" if r.units <= 0 else "Нет себестоимости")
    if not group:
        return Match(*base, reason="Нет индекса отправлений")
    qty = sum(i["quantity"] for i in group)
    if not isclose(qty, r.units):
        return Match(*base, reason=f"В отправлениях {qty:g} шт., в отчёте {r.units:g}. Сверить возвраты")
    notes = []
    expected_cost = expected = 0.
    missing = defaultdict(float)
    for item in sorted(group, key=lambda x: x["lo"] or ""):
        q, day = item["quantity"], item["lo"]
        if item["matches"] != 1 or item["owner"] != client or not isclose(q, item["qty"]):
            missing["Нет однозначной связи с заказом"] += q
            continue
        if not day or day != item["hi"]:
            missing["Неоднозначная дата заказа"] += q
            continue
        prediction = resolve(day, r.article)
        if not prediction or prediction.reason:
            reason = prediction.reason if prediction else "Нет прогноза на дату заказа"
            missing[reason] += q
            notes.append(f"{day} · {q:g} шт. · {reason}")
            continue
        expected += q * prediction.profit
        expected_cost += q * prediction.cost
        sold = f'{item["price"]:.2f}' if item["price"] else "—"
        notes.append(f"{day} · {q:g} шт. · ПЦ прогноза {prediction.price:.2f} ₽ · "
                     f"в отчёте {sold} ₽ · прогноз {prediction.rate:.2f}%")
    if missing:
        return Match(*base, reason=" · ".join(f"{why} ({v:g} шт.)" for why, v in missing.items()),
                     detail=tuple(notes))
    return Match(*base, expected_cost, expected, detail=tuple(notes))


def compare(db, client, run_ids, *, reconstructed=False):
    """Evaluate only fully matched SKU × report groups. Never allocate partial actuals."""
    if not client or not run_ids:
        return []
    rows = []
    with db.read() as con:
        con.execute("BEGIN")
        allowed = _scope(con, client)
        daily = {} if reconstructed else daily_archive(con, client)
        resolve = (_reconstruction(con, client) if reconstructed
                   else lambda day, article: _frozen(daily, day, article))
        periods = []
        for rid in dict.fromkeys(run_ids):
            run = con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
            if run is None:
                raise ValueError("Отчёт заменён. Обновите выбор отчётов.")
            if not allowed(rid):
                raise ValueError("Проверьте кабинет отчёта. Разные кабинеты нельзя объединить.")
            start, end = run["period_start"], run["period_end"]
            if not start or not end:
                raise ValueError("В отчёте не определён период.")
            if any(start <= hi and end >= lo for lo, hi in periods):
                raise ValueError("Выберите отчёты без пересечения дат.")
            periods.append((start, end))
            group = _shipments(con, rid)
            blocked = "Отчёт ещё не полный" if run["status"] != "Готов" else ""
            for a, product in sorted(_products(con, run).items()):
                rows.append(_match(rid, product, run["tax_rate"], group.get(a, ()),
                                   client, resolve, blocked))
    return rows

"""Period reference price before quantity discounts. Never alter financial inputs.

Each order contributes its original quantity for identifying the quantity tier.
Only units sold in this report (less refunds) contribute to the price weight.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import fsum, inf, isclose

from .calculator import _RETURN_TYPES, _type_key
from .excel_reader import REPORT_ACCRUAL, REPORT_REALIZATION, normalize_text, parse_report


SCHEMA = """
CREATE TABLE IF NOT EXISTS ceiling_buyouts (
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    shipment_id TEXT NOT NULL, sku TEXT NOT NULL, article TEXT NOT NULL, quantity REAL NOT NULL,
    PRIMARY KEY(run_id,shipment_id,sku)
);
CREATE TABLE IF NOT EXISTS ceiling_returns (
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    article TEXT NOT NULL, shipment_id TEXT NOT NULL, quantity REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ceiling_volume_steps (
    client TEXT NOT NULL, article TEXT NOT NULL, checked_at TEXT NOT NULL,
    threshold INTEGER NOT NULL, discount REAL NOT NULL,
    PRIMARY KEY (client,article,checked_at,threshold)
);
CREATE TABLE IF NOT EXISTS ceiling_basis (
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    article TEXT NOT NULL, quantity REAL NOT NULL, note TEXT NOT NULL, breakdown TEXT NOT NULL,
    amount REAL NOT NULL,
    PRIMARY KEY(run_id,article)
);
"""
_MSK = timezone(timedelta(hours=3))


def _msk(stamp):
    t = datetime.fromisoformat(stamp)
    return t.astimezone(_MSK) if t.tzinfo else t.replace(tzinfo=_MSK)


def index_returns(con, run_id, sources):
    con.execute("DELETE FROM ceiling_buyouts WHERE run_id=?", (run_id,))
    con.executemany("INSERT OR IGNORE INTO ceiling_buyouts VALUES(?,?,?,?,?)", (
        (run_id, normalize_text(row.shipment), row.sku, row.raw_article or "", row.quantity)
        for source in sources for row in source.realization_rows
        if row.shipment and row.sku and row.quantity > 0
    ))
    con.execute("DELETE FROM ceiling_returns WHERE run_id=?", (run_id,))
    con.executemany("INSERT INTO ceiling_returns VALUES(?,?,?,?)", (
        (run_id, row.article, normalize_text(row.accrual_id), abs(row.quantity))
        for source in sources for row in source.accrual_rows
        if row.article and row.quantity and _type_key(row.accrual_type) in _RETURN_TYPES
    ))


def backfill_returns(con):
    """One-off read of the original reports, verified against their saved digests."""
    for run_id, in con.execute("SELECT id FROM runs WHERE ceiling_shipments_indexed=1").fetchall():
        sources = []
        for path, digest in con.execute(
            "SELECT stored_path,file_hash FROM source_files WHERE run_id=? AND report_type IN (?,?)",
            (run_id, REPORT_ACCRUAL, REPORT_REALIZATION),
        ):
            try:
                source = parse_report(path)
            except (ValueError, OSError):
                continue
            if source.file_hash == digest and source.report_type in (REPORT_ACCRUAL, REPORT_REALIZATION):
                sources.append(source)
        index_returns(con, run_id, sources)


def record_steps(con, client, checked_at, steps):
    """Store the seller's actual per-product tiers, never a global default."""
    for article, levels in steps.items():
        con.execute("DELETE FROM ceiling_volume_steps WHERE client=? AND article=? AND checked_at=?",
                    (client, article, checked_at))
        # An explicit disabled setting must supersede an earlier active scale.
        for threshold, percent in levels or [(1, 0)]:
            if threshold < 1 or not 0 <= percent < 100:
                raise ValueError("Недопустимый уровень скидки за количество.")
            con.execute("INSERT INTO ceiling_volume_steps VALUES(?,?,?,?,?)",
                        (client, article, checked_at, threshold, percent))


def _prices(con):
    seen = defaultdict(set)
    for client, article, value, dt in con.execute("""
        SELECT client_id,article,price_kopecks,observed_at FROM ozon_price_observations WHERE kind='seller'
        UNION ALL SELECT client_id,article,price_kopecks,confirmed_at FROM ozon_price_observations WHERE kind='seller'
        UNION ALL SELECT o.client_id,o.article,o.price_kopecks,c.checked_at
        FROM ozon_price_observations o JOIN ozon_price_confirmations c ON o.id=c.observation_id
        WHERE o.kind='seller'"""):
        if dt:
            seen[client, article].add((_msk(dt), value / 100))
    return {key: sorted(v) for key, v in seen.items()}


@dataclass
class Sale:
    run: int
    account: str
    article: str
    posting: str
    day: int
    qty: float
    ordered: float
    charged: float
    accepted: datetime | None
    base: float | None = None
    source: str = ""


def _sales(con, accounts):
    orders = defaultdict(list)
    totals = Counter()
    for row in con.execute("SELECT client,number,posting,article,qty,accepted,tariff FROM ozon_order_lines"):
        client, number, posting, art, qty, stamp, tariff = row
        orders[posting, art].append(row)
        if number:
            totals[client, number, art] += qty
    raw = list(con.execute("""
        SELECT s.run_id,s.article,s.order_id,s.shipment_id,s.quantity,s.order_day,s.price
        FROM ceiling_price_shipments s JOIN runs r ON r.id=s.run_id
        WHERE r.status!='Неполный' AND r.ceiling_shipments_indexed=1"""))
    # A posting may occur in two overlapping copies of a report.
    by_order = defaultdict(dict)
    for run, art, number, posting, qty, day, price in raw:
        by_order[accounts.get(run, ""), number or posting, art][posting] = qty
    counts = {k: fsum(v.values()) for k, v in by_order.items()}
    clients = {row[0] for rows in orders.values() for row in rows} | set(accounts.values())
    clients.update(row[0] for row in con.execute("SELECT DISTINCT client FROM ceiling_volume_steps"))
    clients.update(row[0] for row in con.execute("SELECT DISTINCT client_id FROM ozon_price_observations"))
    # A legacy XLSX has no cabinet ID. Never infer one if there is more than one seller.
    only = next(iter(clients)) if len(clients) == 1 else ""
    # A buyout file contains the settlement, not the pre-discount reference.
    # Reuse only orders confirmed by posting, SKU, account and quantity.
    for run, client, art, number, posting, qty, stamp, tariff in con.execute("""
        SELECT b.run_id,o.client,o.article,o.number,o.posting,o.qty,o.accepted,o.tariff
        FROM ceiling_buyouts b JOIN ozon_order_lines o ON o.posting=b.shipment_id AND o.sku=b.sku
        JOIN runs r ON r.id=b.run_id
        WHERE r.status!='Неполный' AND b.quantity=o.qty AND o.tariff>0 AND o.qty>0
        AND (b.article='' OR b.article=o.article)
        AND NOT EXISTS (SELECT 1 FROM ceiling_price_shipments s WHERE s.run_id=b.run_id
            AND s.article=o.article AND s.shipment_id=b.shipment_id)"""):
        if client == accounts.get(run, only) and stamp:
            raw.append((run, art, number, posting, qty, stamp, tariff / (100 * qty)))
            counts.setdefault((accounts.get(run, ""), number or posting, art), qty)
    for run, art, number, posting, qty, day, price in raw:
        if not day or not price or price <= 0 or qty <= 0:
            continue
        account = accounts.get(run, only)
        n = max(qty, counts[accounts.get(run, ""), number or posting, art])
        accepted = None
        matches = [r for r in orders.get((posting, art), ()) if r[0] == account
                   and r[4] == qty and (r[6] is None or abs(r[6] - price * qty * 100) < .01)]
        if len(matches) == 1:
            _, order_no, _, _, _, stamp, _ = matches[0]
            if order_no:
                n = max(n, totals[account, order_no, art])
            if stamp:
                accepted = _msk(stamp)
        yield Sale(run, account, art, posting, (accepted or _msk(day)).toordinal(), qty, n, price, accepted)


def _direct(sale, checks):
    if not sale.accepted or not checks:
        return None
    idx = bisect_right(checks, (sale.accepted, inf))
    if not idx:
        return None
    before, amount = checks[idx - 1]
    if sale.accepted - before > timedelta(days=1) or amount < sale.charged:
        return None
    if amount == sale.charged:
        return amount
    if (sale.ordered > 1 and idx < len(checks) and checks[idx][1] == amount
            and checks[idx][0] - sale.accepted <= timedelta(days=2)):
        return amount
    return None


def _tiers(con):
    result = defaultdict(lambda: defaultdict(list))
    for client, a, dt, n, pct in con.execute("SELECT * FROM ceiling_volume_steps ORDER BY checked_at,threshold"):
        result[client, a][_msk(dt)].append((n, pct))
    return result


def _recover(sale, levels, nearby):
    """Resolve against observed amounts instead of dividing a rounded price by a guessed discount."""
    day, price = sale.day, sale.charged
    order_time = sale.accepted or datetime.fromordinal(day).replace(tzinfo=_MSK)
    snapshot = max((d for d in levels if d <= order_time), default=min(levels, default=None))
    applicable = [(n, d) for n, d in levels.get(snapshot, ()) if n <= sale.ordered]
    pct = max(applicable, default=(0, 0))[1]
    known = snapshot is not None and snapshot <= order_time
    if known and not pct:
        return price, "tier"
    # The most recent settings may be different from historical ones. An
    # independent single sale or price observation must support a backcast.
    candidates = [(abs(d-day), p, d) for d, p in nearby if abs(d-day) <= 31 and p >= price]
    if pct:
        matches = {p for _, p, _ in candidates if abs(p*(1-pct/100) - price) <= .500001}
        if len(matches) == 1:
            matched = matches.pop()
            # An old order may have had a different discount. A conflicting
            # nearby base must not lose to a distant coincidence.
            close = {p for dist, p, _ in candidates if dist <= 7}
            if known or not close or matched in close:
                return matched, "restored"
        elif len(matches) > 1:
            return None, "unknown"
        elif known and not matches and float(price).is_integer():
            # If two whole-ruble prices give the same discounted amount, skip.
            lo, hi = (price-.5)/(1-pct/100), (price+.5)/(1-pct/100)
            if int(hi) > lo and int(hi)-1 < lo and not candidates:
                return float(int(hi)), "estimate"
        if known:
            return None, "unknown"
    # The shape of older promotions is not known. Only a single nearby
    # full price supported by independent orders can serve as an estimate.
    for days in (0, 3, 7):
        pool = {v for dist, v, _ in candidates if dist <= days}
        if len(pool) == 1:
            base = next(iter(pool))
            if base == price or (price >= base * .8 and sum(
                1 for dist, v, _ in candidates if v == base and dist <= 7) >= 2):
                return base, "estimate"
    if (not levels and not sale.accepted and sale.qty == sale.ordered
            and not any(dist <= 7 for dist, _, _ in candidates)):
        # Standalone legacy spreadsheets without linked orders or any price
        # checks have only a provisional, explicitly unverified, unit amount.
        return price, "report"
    return None, "unknown"

def calculate_period_prices(con, accounts):
    sales = list(_sales(con, accounts))
    prices = _prices(con)
    steps = _tiers(con)
    anchors = defaultdict(list)
    seen = set()
    for s in sales:
        key = s.account, s.article
        s.base = _direct(s, prices.get(key))
        if s.base is not None:
            s.source = "api"
        elif s.ordered == 1:
            s.base, s.source = s.charged, "single"
        if s.base is not None and (key, s.posting) not in seen:
            anchors[key].append((s.day, s.base))
            seen.add((key, s.posting))
    # Collapse repeated checks on the same day, retaining distinct amounts.
    for key, seq in prices.items():
        anchors[key].extend(sorted({(dt.toordinal(), p) for dt, p in seq}))

    basis = defaultdict(list)
    in_run, elsewhere = {}, defaultdict(set)
    run_clients = {}
    for s in sales:
        run_clients[s.run] = s.account
        if s.base is None:
            key = s.account, s.article
            s.base, s.source = _recover(s, steps.get(key, {}), anchors[key])
        in_run[s.run, s.article, s.posting] = (s.base, s.source)
        elsewhere[s.account, s.article, s.posting].add((s.base, s.source))
        basis[s.run, s.article].append((s.base, s.qty, s.source))
    for run, art, shipment, qty in con.execute("SELECT * FROM ceiling_returns"):
        hit = in_run.get((run, art, shipment))
        if not hit:
            client = run_clients.get(run, accounts.get(run))
            if client is None and len(set(run_clients.values())) == 1:
                client = next(iter(run_clients.values()))
            matches = elsewhere.get((client, art, shipment), set())
            if len(matches) == 1:
                hit = next(iter(matches))
        price, source = hit or (None, "unknown")
        basis[run, art].append((price, -qty, source))

    records = con.execute("""SELECT p.run_id,p.article,p.units,p.ceiling_price
        FROM product_results p JOIN runs r ON r.id=p.run_id
        WHERE r.status!='Неполный' AND r.ceiling_shipments_indexed=1
        AND p.run_id IN (SELECT run_id FROM source_files WHERE report_type=?)""", (REPORT_ACCRUAL,))
    rows, changes = [], []
    for run, art, units, saved in records:
        portions = basis.get((run, art), [])
        net = Counter()
        sources = set()
        for price, weight, source in portions:
            if price is not None:
                net[price] += weight
                sources.add(source)
        n = fsum(net.values())
        amount = fsum(p*q for p, q in net.items())
        note = ""
        if n > 0 and units > 0 and amount > 0:
            value = amount/n
            if n > units + 1e-6:
                note = f"Оценка · в отправлениях {n:g} шт., в отчёте {units:g}"
            elif not isclose(n, units):
                note = f"Частично · {n:g} из {units:g} шт."
            elif any(p is None for p, _, _ in portions):
                note = "Оценка · неполные данные"
            elif "estimate" in sources:
                note = "Оценка по соседним заказам"
            elif "restored" in sources:
                note = "Восстановлено по заказам"
            elif "report" in sources:
                note = "Отчёт · скидка не проверена"
            elif sources == {"api"}:
                note = "ПЦ по истории API"
            else:
                note = "ПЦ по продажам"
        else:
            value = None
            if units > 0:
                note = "Укажите цену"
        if value != saved:
            changes.append((value, run, art))
        if portions or units > 0:
            detail = " + ".join(f"{p:g} ₽ × {n0:g}" for p, n0 in sorted(net.items()) if n0)
            weight = min(units, n) if units > 0 else n
            rows.append((run, art, weight, note, detail, value * weight if value else amount))
    previous = {(r[0], r[1]): tuple(r) for r in con.execute("SELECT * FROM ceiling_basis")}
    updates = [row for row in rows if previous.pop(row[:2], None) != row]
    con.executemany("DELETE FROM ceiling_basis WHERE run_id=? AND article=?", previous.keys())
    con.executemany("INSERT OR REPLACE INTO ceiling_basis VALUES(?,?,?,?,?,?)", updates)
    con.executemany("UPDATE product_results SET ceiling_price=? WHERE run_id=? AND article=?", changes)

"""Account-scoped order coverage and incremental updates. The financial ledger is separate."""
from __future__ import annotations

import sqlite3
from dataclasses import astuple
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path

from .marketplace_journal import OZON_API, record
from .order_files import SCHEMES, merge_csv, parse_orders, status_group
from .seller_accrual_period import retry_ozon_request
from .seller_prices import SellerPriceError, SellerRateLimitError
from .seller_reports import REPORT_NAMES, atomic_write_report

DAY = timedelta(days=1)
ORDER_SCHEMA = """
    CREATE TABLE IF NOT EXISTS ozon_order_lines (
        client TEXT NOT NULL, scheme TEXT NOT NULL, posting TEXT NOT NULL, sku TEXT NOT NULL,
        article TEXT NOT NULL, number TEXT NOT NULL, accepted TEXT NOT NULL, delivered TEXT NOT NULL,
        status TEXT NOT NULL, qty INTEGER NOT NULL, paid INTEGER, currency TEXT NOT NULL, tariff INTEGER,
        lo TEXT NOT NULL, hi TEXT NOT NULL, is_open INTEGER NOT NULL, PRIMARY KEY(client,scheme,posting,sku));
    CREATE INDEX IF NOT EXISTS ix_ozon_orders_open ON ozon_order_lines(client,scheme,is_open,lo,hi);
    CREATE TABLE IF NOT EXISTS ozon_order_days (
        client TEXT NOT NULL, scheme TEXT NOT NULL, day TEXT NOT NULL, checked_on TEXT,
        PRIMARY KEY(client,scheme,day));
    CREATE TABLE IF NOT EXISTS ozon_order_migrated (
        client TEXT NOT NULL, scheme TEXT NOT NULL, month TEXT NOT NULL, PRIMARY KEY(client,scheme,month));
"""


def _days(a, b):
    return (a + n * DAY for n in range((b - a).days + 1))


def _bounds(line, first=None, last=None):
    # Legacy CSV does not give a zone. A late UTC timestamp can belong to the following
    # Moscow API day. An explicit API range is stronger evidence than a bare CSV date.
    at = datetime.fromisoformat(line.accepted)
    lo = hi = at.date()
    if at.tzinfo is None and at.hour >= 21:
        hi += DAY
    if first is not None:
        lo, hi = max(lo, first), min(hi, last)
        if lo > hi:
            raise SellerPriceError("Дата заказа вне запрошенного периода. Прежние данные сохранены.")
    return str(lo), str(hi)


_INSERT = """INSERT INTO ozon_order_lines
    (client,scheme,posting,sku,article,number,accepted,delivered,status,qty,paid,currency,tariff,lo,hi,is_open)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
_REPLACE = """ ON CONFLICT(client,scheme,posting,sku) DO UPDATE SET
    article=excluded.article,number=excluded.number,accepted=excluded.accepted,delivered=excluded.delivered,
    status=excluded.status,qty=excluded.qty,paid=excluded.paid,currency=excluded.currency,tariff=excluded.tariff,
    lo=excluded.lo,hi=excluded.hi,is_open=excluded.is_open"""


def _write_lines(con, client, scheme, lines, first=None, last=None, *, replace=False):
    return con.executemany(_INSERT + (_REPLACE if replace else " ON CONFLICT DO NOTHING"), (
        (client, scheme, *astuple(line), *_bounds(line, first, last), int(status_group(line.status) == "open"))
        for line in lines
    )).rowcount


def import_orders(db, client, scheme, paths):
    # Importing a historical CSV adds evidence, never claims entire days were checked
    # and never overwrites a more recent API status.
    with db.transaction() as con:
        count = 0
        for path in paths:
            report = parse_orders(Path(path).read_bytes(), scheme)
            if report.scheme not in SCHEMES:
                raise SellerPriceError("Не удалось определить, FBO это или FBS. Выберите схему выгрузки.")
            count += _write_lines(con, client, report.scheme, report.lines)
        return count


def _month_end(first):
    return (first.replace(day=28) + 4 * DAY).replace(day=1) - DAY


def seed_legacy(db, folder, client, scheme, today):
    with db.read() as con:
        migrated = {r[0] for r in con.execute("SELECT month FROM ozon_order_migrated WHERE client=? AND scheme=?",
                                               (client, scheme))}
    warnings = []
    for path in sorted((folder / "orders-by-month").glob("????-??/" + scheme + ".csv")):
        month = path.parent.name
        if month in migrated:
            continue
        try:
            first = date.fromisoformat(month + "-01")
            if first > today:
                continue
            report = parse_orders(path.read_bytes(), scheme)
            last = min(today, _month_end(first))
            # Complete v0.5.53 exports started on the first of the month. Prove an elapsed
            # day from a later order or actual delivery, not from the file's modification time.
            evidence = [date.fromisoformat(r.accepted[:10]) for r in report.lines]
            evidence.extend(date.fromisoformat(r.delivered[:10]) for r in report.lines
                            if r.delivered and status_group(r.status) == "delivered")
            proved_at = min(max(evidence, default=first), today)
            with db.transaction() as con:
                _write_lines(con, client, scheme, report.lines, first, last)
                for day in _days(first, last):
                    con.execute("INSERT INTO ozon_order_days VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                                (client, scheme, str(day), str(proved_at) if day < proved_at else None))
                con.execute("INSERT OR IGNORE INTO ozon_order_migrated VALUES(?,?,?)", (client, scheme, month))
        except (ValueError, OSError):
            warnings.append(f"{REPORT_NAMES[scheme]}: прежний CSV за {month} не удалось прочитать; он не подтверждает даты.")
    # Older one-day downloads in the same account can also be reused. A delivery
    # later than that day proves the snapshot was made after the day closed.
    for path in sorted(folder.glob("????-??-??/" + scheme + ".csv")):
        stamp = "day:" + path.parent.name
        if stamp in migrated:
            continue
        try:
            day = date.fromisoformat(path.parent.name)
            if day > today:
                continue
            report = parse_orders(path.read_bytes(), scheme)
            evidence = [date.fromisoformat(r.delivered[:10]) for r in report.lines
                        if r.delivered and status_group(r.status) == "delivered"]
            checked = str(min(max([day, *evidence]), today))
            with db.transaction() as con:
                _write_lines(con, client, scheme, report.lines, day, day)
                con.execute("""INSERT INTO ozon_order_days VALUES(?,?,?,?)
                    ON CONFLICT(client,scheme,day) DO UPDATE SET checked_on=
                    MAX(COALESCE(ozon_order_days.checked_on,''),excluded.checked_on)""",
                            (client, scheme, str(day), checked))
                con.execute("INSERT OR IGNORE INTO ozon_order_migrated VALUES(?,?,?)", (client, scheme, stamp))
        except (ValueError, OSError):
            warnings.append(f"{REPORT_NAMES[scheme]}: сохранённый CSV за {path.parent.name} не подтверждает дату.")
    return warnings


def order_plan(db, client, scheme, today, start):
    with db.transaction() as con:
        anchor = "orders_from:" + client + ":" + scheme
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (anchor, str(start)))
        start = min(start, date.fromisoformat(con.execute("SELECT value FROM settings WHERE key=?", (anchor,)).fetchone()[0]))
        con.executemany("INSERT OR IGNORE INTO ozon_order_days VALUES(?,?,?,NULL)",
                        ((client, scheme, str(day)) for day in _days(start, today)))
        wanted = {date.fromisoformat(r[0]) for r in con.execute(
            "SELECT day FROM ozon_order_days WHERE client=? AND scheme=? AND day<=? AND (checked_on IS NULL OR checked_on<=day)",
            (client, scheme, str(today)))}
        checked_today = {r[0] for r in con.execute(
            "SELECT day FROM ozon_order_days WHERE client=? AND scheme=? AND checked_on=?",
            (client, scheme, str(today)))}
        for lo, hi in con.execute("SELECT DISTINCT lo,hi FROM ozon_order_lines WHERE client=? AND scheme=? AND is_open=1",
                                  (client, scheme)):
            wanted.update(day for day in _days(date.fromisoformat(lo), min(today, date.fromisoformat(hi)))
                          if str(day) not in checked_today)
    wanted.add(today)
    # Combine adjacent dates within each calendar month; start with the current month.
    spans = []
    for _, grouped in groupby(enumerate(sorted(wanted)), lambda item: (item[1].replace(day=1), item[1].toordinal()-item[0])):
        days = [day for _, day in grouped]
        spans.append((days[0], days[-1]))
    return sorted(spans, key=lambda span: (-span[0].replace(day=1).toordinal(), span[0]))


def _save_range(db, folder, client, scheme, first, last, today, contents, cancelled):
    data = parse_orders(contents, scheme)
    month = first.strftime("%Y-%m")
    target = folder / "orders-by-month" / month / (scheme + ".csv")
    with db.transaction() as con:
        expected = {(r[0], r[1]) for r in con.execute(
            "SELECT posting,sku FROM ozon_order_lines WHERE client=? AND scheme=? AND lo>=? AND hi<=?",
            (client, scheme, str(first), str(last)))}
        if expected - data.raw.keys():
            raise SellerPriceError("В новом CSV нет ранее полученных позиций за эти даты. Прежние данные сохранены.")
        full = first.day == 1 and last == min(_month_end(first), today)
        merged = False
        if target.is_file():
            try:
                old = parse_orders(target.read_bytes(), scheme)
            except SellerPriceError:
                pass  # Only a verified full replacement may supersede an unreadable master.
            else:
                contents = merge_csv(old, data)
                merged = True
        if not merged and not full:
            # E.g. after restoring only the database, never label a partial file as a whole month.
            target = folder / "orders-by-period" / month / f"{scheme}_{first}_{last}.csv"
        _write_lines(con, client, scheme, data.lines, first, last, replace=True)
        con.executemany("""INSERT INTO ozon_order_days VALUES(?,?,?,?)
            ON CONFLICT(client,scheme,day) DO UPDATE SET checked_on=excluded.checked_on""",
                        ((client, scheme, str(day), str(today)) for day in _days(first, last)))
        if full or merged:
            con.execute("INSERT OR IGNORE INTO ozon_order_migrated VALUES(?,?,?)", (client, scheme, month))
        if cancelled():
            raise SellerPriceError("Загрузка остановлена.")
        atomic_write_report(target, contents)
    return len(data.lines)


def sync_orders(db, folder, account, api, today, notify, result, cancelled):
    first = (today.replace(day=1) - DAY).replace(day=1)
    for scheme in SCHEMES:
        label = REPORT_NAMES[scheme]
        try:
            result.errors.extend(seed_legacy(db, folder, account, scheme, today))
            spans = order_plan(db, account, scheme, today, first)
        except (OSError, ValueError, sqlite3.Error, SellerPriceError) as error:
            result.errors.append(f"{label}: не удалось проверить сохранённые заказы. {error}")
            record(db, OZON_API, label, "failed", "Не удалось подготовить запрос заказов.", (str(error),))
            continue
        if not spans:
            record(db, OZON_API, label, "skipped", "Нет дат, требующих обновления.")
        saved = rows = 0
        for index, (start, end) in enumerate(spans):
            period = f"{start:%d.%m.%Y}" if start == end else f"{start:%d.%m.%Y}–{end:%d.%m.%Y}"
            if cancelled():
                record(db, OZON_API, label, "cancelled", f"Проверка заказов остановлена. Следующий период: {period}.")
                return
            notify(f"{label} · {period}…")
            try:
                reply = retry_ozon_request(
                    lambda: api.fetch_orders_period(scheme, start, end),
                    waiting=lambda seconds: notify(f"{label} · {period}: повторим через {seconds} сек."),
                    cancelled=cancelled, retry_connection=False)
                if cancelled():
                    record(db, OZON_API, label, "cancelled", f"{period}: полученный ответ не сохранён.")
                    return
                count = _save_range(db, folder, account, scheme, start, end, today, reply.contents, cancelled)
                rows += count
                saved += (end - start).days + 1
                state = "success" if count else "empty"
                record(db, OZON_API, label, state, f"{period}: сохранено строк из CSV — {count}.")
            except (SellerPriceError, OSError, ValueError, sqlite3.Error) as error:
                if cancelled():
                    record(db, OZON_API, label, "cancelled", f"{period}: проверка остановлена.")
                    return
                result.errors.append(f"{label} за {period}: {error} Даты остаются для проверки.")
                record(db, OZON_API, label, "failed", f"{period}: заказы не обновлены.", (str(error),))
                # Don't send another set of requests immediately after an exhausted rate limit.
                if isinstance(error, SellerRateLimitError):
                    if index + 1 < len(spans):
                        record(db, OZON_API, label, "skipped", "Остальные периоды отложены из-за лимита Ozon.",
                               (f"{lo:%d.%m.%Y}–{hi:%d.%m.%Y}" for lo, hi in spans[index + 1:]))
                    break
        result.progress.append(f"{label}: проверено дней {saved}, строк в полученных CSV: {rows}.")

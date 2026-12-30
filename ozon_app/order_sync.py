"""Account-scoped order coverage and incremental updates. The financial ledger is separate."""
from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import astuple, replace
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path

from .marketplace_journal import OZON_API, record, record_in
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


def order_plan(db, client, scheme, today, start, *, direct=False):
    recent_start = start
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
                          if direct or str(day) not in checked_today)
        if direct:
            # Legacy CSV times have no zone. Reconcile recent affected months with
            # actual in_process_at once. Later direct reads leave no naive timestamps.
            for (month,) in con.execute("""SELECT DISTINCT substr(lo,1,7) FROM ozon_order_lines
                    WHERE client=? AND scheme=? AND lo BETWEEN ? AND ? AND length(accepted)=19""",
                                        (client, scheme, str(recent_start), str(today))):
                begin = date.fromisoformat(month + "-01")
                wanted.update((max(begin, recent_start), min(_month_end(begin), today)))
    wanted.add(today)
    # One API interval per affected month also refreshes open postings on a second
    # run today. Keep the old, narrower plan for report-only clients.
    spans = []
    def group(item):
        index, day = item
        return day.replace(day=1), 0 if direct else day.toordinal() - index

    for _, grouped in groupby(enumerate(sorted(wanted)), group):
        days = [day for _, day in grouped]
        spans.append((days[0], days[-1]))
    return sorted(spans, key=lambda span: (-span[0].replace(day=1).toordinal(), span[0]))


def _archive_csv(folder, scheme, first, last, today, contents, data):
    month = first.strftime("%Y-%m")
    target = folder / "orders-by-month" / month / (scheme + ".csv")
    full = first.day == 1 and last == min(_month_end(first), today)
    if target.is_file():
        try:
            old = parse_orders(target.read_bytes(), scheme)
        except SellerPriceError:
            pass  # Only a verified full replacement may supersede an unreadable master.
        else:
            return target, merge_csv(old, data), month
    if full:
        return target, contents, month
    # After restoring only the database, never label a partial file as a whole month.
    return folder / "orders-by-period" / month / f"{scheme}_{first}_{last}.csv", contents, None


def _period(first, last):
    return f"{first:%d.%m.%Y}" if first == last else f"{first:%d.%m.%Y}–{last:%d.%m.%Y}"


def _reconcile(con, client, scheme, first, last, lines, direct):
    before = {(r["posting"], r["sku"]): r for r in con.execute(
        "SELECT * FROM ozon_order_lines WHERE client=? AND scheme=? AND lo<=? AND hi>=?",
        (client, scheme, str(last), str(first)))}
    expected = {key for key, r in before.items() if r["lo"] >= str(first) and r["hi"] <= str(last)}
    missing = expected.difference(line.key for line in lines)
    if missing:
        raise SellerPriceError(f"В ответе нет ранее полученных позиций за эти даты — {len(missing)}.")
    result, added, changed = [], set(), set()
    for line in lines:
        old = before.get(line.key)
        if old is None:
            added.add(line.posting)
        else:
            if not old["is_open"] and status_group(line.status) == "open":
                raise SellerPriceError("В ответе завершённое отправление снова в работе. Проверьте статус в Ozon.")
            # A reserve FBO report may only say «Доставляется» even at the pickup point.
            if not direct and line.status == "Доставляется" and old["status"] == "Ожидает в ПВЗ":
                line = replace(line, status=old["status"])
            if line.status != old["status"]:
                changed.add(line.posting)
            if not direct and datetime.fromisoformat(old["accepted"]).tzinfo:
                line = replace(line, accepted=old["accepted"])
            # The posting lists omit receipt time. A blank value must not erase a
            # confirmed delivery date or a previously known buyer payment.
            line = replace(line, number=line.number or old["number"],
                           delivered=(line.delivered or old["delivered"])
                           if status_group(line.status) == "delivered" else "",
                           paid=old["paid"] if line.paid is None else line.paid,
                           currency=old["currency"] if line.paid is None else line.currency,
                           tariff=old["tariff"] if line.tariff is None and line.qty == old["qty"] else line.tariff)
        result.append(line)
    return result, len(added.difference(key[0] for key in before)), len(changed)


def _save_range(db, folder, client, scheme, first, last, today, contents, cancelled, *,
                direct_lines=None, fallback_reason=""):
    direct = direct_lines is not None
    if not direct:
        data = parse_orders(contents, scheme)
        target, contents, month = _archive_csv(folder, scheme, first, last, today, contents, data)
    source = "Прямой API" if direct else ("Резервный CSV" if fallback_reason else "CSV")
    with db.transaction() as con:
        lines, added, changed = _reconcile(con, client, scheme, first, last,
                                           direct_lines if direct else data.lines, direct)
        _write_lines(con, client, scheme, lines, first, last, replace=True)
        con.executemany("""INSERT INTO ozon_order_days VALUES(?,?,?,?)
            ON CONFLICT(client,scheme,day) DO UPDATE SET checked_on=excluded.checked_on""",
                        ((client, scheme, str(day), str(today)) for day in _days(first, last)))
        if not direct and month:
            con.execute("INSERT OR IGNORE INTO ozon_order_migrated VALUES(?,?,?)", (client, scheme, month))
        statuses = {line.posting: line.status for line in lines}
        details = [f"Причина перехода на CSV — {fallback_reason}"] if fallback_reason else []
        details.extend(f"{key} — {n}" for key, n in sorted(Counter(statuses.values()).items()))
        undated = {line.posting for line in lines if status_group(line.status) == "delivered" and not line.delivered}
        if undated:
            details.append(f"Без точной даты вручения — {len(undated)}. Дата отправки не использована.")
        unpaid = sum(line.paid is None for line in lines)
        if unpaid:
            details.append(f"Без подтверждённой оплаты за штуку — {unpaid} поз.")
        record_in(con, OZON_API, REPORT_NAMES[scheme], "success" if lines else "empty",
                  f"{_period(first, last)}. {source}. Отправлений — {len(statuses)}, позиций — {len(lines)}, "
                  f"новых отправлений — {added}, изменений статуса — {changed}.", details)
        if cancelled():
            raise SellerPriceError("Загрузка остановлена.")
        if not direct:
            atomic_write_report(target, contents)
    return len(lines)


def sync_orders(db, folder, account, api, today, notify, result, cancelled):
    first = (today.replace(day=1) - DAY).replace(day=1)
    fetch_direct = getattr(api, "fetch_order_lines", None)
    for scheme in SCHEMES:
        label = REPORT_NAMES[scheme]
        try:
            result.errors.extend(seed_legacy(db, folder, account, scheme, today))
            spans = order_plan(db, account, scheme, today, first, direct=fetch_direct is not None)
        except (OSError, ValueError, sqlite3.Error, SellerPriceError) as error:
            result.errors.append(f"{label}: не удалось проверить сохранённые заказы. {error}")
            record(db, OZON_API, label, "failed", "Не удалось подготовить запрос заказов.", (str(error),))
            continue
        if not spans:
            record(db, OZON_API, label, "skipped", "Нет дат, требующих обновления.")
        saved = rows = api_rows = csv_periods = 0
        for index, (start, end) in enumerate(spans):
            period = _period(start, end)
            if cancelled():
                record(db, OZON_API, label, "cancelled", f"Проверка заказов остановлена. Следующий период: {period}.")
                return
            reason = ""
            source = "прямой API" if fetch_direct is not None else "CSV"
            notify(f"{label} · {period} · {source}…")

            def waiting(seconds):
                notify(f"{label} · {period}: повторим через {seconds} сек.")

            try:
                if fetch_direct is not None:
                    try:
                        lines = retry_ozon_request(
                            lambda: fetch_direct(scheme, start, end, cancelled=cancelled),
                            waiting=waiting, cancelled=cancelled, delays=(2, 4))
                        count = _save_range(db, folder, account, scheme, start, end, today, None, cancelled,
                                            direct_lines=lines)
                        api_rows += count
                    except SellerPriceError as error:
                        if cancelled():
                            raise
                        reason = str(error) or "Нет подтверждённого списка отправлений."
                        source = "резервный CSV"
                        record(db, OZON_API, label, "started",
                               f"{period}. Прямой API не подтвердил заказы. Запрашиваем резервный CSV.", (reason,))
                        notify(f"{label} · {period} · {source}…")
                if fetch_direct is None or reason:
                    reply = retry_ozon_request(
                        lambda: api.fetch_orders_period(scheme, start, end),
                        waiting=waiting, cancelled=cancelled, retry_connection=False)
                    if cancelled():
                        raise SellerPriceError("Загрузка остановлена.")
                    count = _save_range(db, folder, account, scheme, start, end, today, reply.contents,
                                        cancelled, fallback_reason=reason)
                    csv_periods += 1
                rows += count
                saved += (end - start).days + 1
            except (SellerPriceError, OSError, ValueError, sqlite3.Error) as error:
                if cancelled():
                    record(db, OZON_API, label, "cancelled", f"{period}. Проверка остановлена ({source}).")
                    return
                details = [f"Прямой API — {reason}"] if reason else []
                details.append(f"{source} — {error}")
                result.errors.append(f"{label} за {period}: {' '.join(details)} Даты остаются для проверки.")
                record(db, OZON_API, label, "failed", f"{period}. Заказы не обновлены, прежние данные сохранены.",
                       details)
                # Don't send another set of requests immediately after an exhausted rate limit.
                if isinstance(error, SellerRateLimitError):
                    if index + 1 < len(spans):
                        record(db, OZON_API, label, "skipped", "Остальные периоды отложены из-за лимита Ozon.",
                               (f"{lo:%d.%m.%Y}–{hi:%d.%m.%Y}" for lo, hi in spans[index + 1:]))
                    break
        reserve = (f"Через CSV — {rows - api_rows} поз., периодов — {csv_periods}."
                   if csv_periods else "CSV не использовался.")
        result.progress.append(f"{label}: проверено дней {saved}, позиций {rows}. "
                               f"Прямой API — {api_rows} поз. {reserve}")

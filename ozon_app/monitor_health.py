"""Durable recovery policy and per-card metrics shared by the monitor and the UI."""
import re
from datetime import datetime

from .competitor_stop import RETRY_JOB, active_wb, put, setting
from .marketplace_journal import OZON_CHROME, record_in

SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_attempts(
    job TEXT PRIMARY KEY, origin TEXT NOT NULL, attempt INTEGER NOT NULL,
    started REAL NOT NULL, last_progress REAL, retries INTEGER DEFAULT 0,
    reason TEXT DEFAULT '', paused_at REAL, resume_at REAL, needs_user INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS monitor_checks(
    platform TEXT NOT NULL, job TEXT NOT NULL, product TEXT NOT NULL, opened REAL,
    checked REAL NOT NULL, duration_ms INTEGER, requests INTEGER, http INTEGER,
    request_type TEXT, result TEXT NOT NULL, region TEXT, pickup TEXT,
    price INTEGER, regular INTEGER, orders INTEGER, PRIMARY KEY(platform,job,product)
);
CREATE INDEX IF NOT EXISTS monitor_history ON monitor_checks(platform,checked);
"""
INTERVAL = "competitor_card_interval"
HOLD = "browser_manual_hold"
PAUSE = "browser_prices_access_pause_until"
REASON = "browser_prices_access_state"
CHECK = "Проверка доступа к Ozon"
MAX_RETRIES = 3


def interval(con):
    try:
        return min(120, max(6, int(setting(con, INTERVAL, "8"))))
    except ValueError:
        return 8


def register(con, job_id, now, parent=None):
    parent_row = con.execute("SELECT origin,attempt FROM monitor_attempts WHERE job=?", (parent,)).fetchone()
    origin, number = (parent_row[0], parent_row[1]+1) if parent_row else (job_id, 1)
    con.execute("""INSERT OR IGNORE INTO monitor_attempts(job,origin,attempt,started)
                   VALUES(?,?,?,?)""", (job_id, origin, number, now))


def number(value, upper):
    return int(value) if type(value) in (int, float) and 0 <= value <= upper else None


def checkpoint(con, job_id, row, now, verified=None):
    """Only persist whitelisted fields. Prices pass the same validation as final reports."""
    status = str(row.get("status", "unknown"))
    if not re.fullmatch("[a-z0-9_:]{1,50}", status):
        status = "unknown"
    if status == "ok" and not verified:
        status = "unverified"
    stats = row.get("diagnostics")
    stats = stats if isinstance(stats, dict) else {}
    point = str(stats.get("pickup", ""))
    if not verified or not re.fullmatch(r"\d{2,6}-\d{2,6}", point):
        point = None
    opened = number(stats.get("opened_ms"), 10**13)
    checked = datetime.fromisoformat(verified[0]).timestamp() if verified else now
    con.execute("""INSERT INTO monitor_checks(platform,job,product,opened,checked,duration_ms,
             requests,http,request_type,result,region,pickup,price,regular,orders)
             VALUES('Ozon',?,?,?,?,?,?,?,?,?,?,?,?,?,?)
             ON CONFLICT(platform,job,product) DO UPDATE SET
             result=excluded.result, price=excluded.price, regular=excluded.regular,
             region=excluded.region, pickup=excluded.pickup
             WHERE monitor_checks.price IS NULL OR excluded.price IS NOT NULL""",
             (job_id, row["product_id"], opened/1000 if opened else None, checked,
              number(stats.get("duration_ms"), 86400000), number(stats.get("requests"), 1000000),
              number(stats.get("http"), 599), "main_frame" if stats.get("http") else None, status,
              "Москва" if verified else None, point,
              verified[1] if verified else None, verified[2] if verified else None,
              number(row.get("orders"),10**9) if verified else None))
    con.execute("UPDATE monitor_attempts SET last_progress=? WHERE job=?", (now, job_id))


def policy(reason, status, stage, attempt):
    if stage == "login_required" or status == "http_denied:401" or reason == "login_required":
        return "Требуется вход в Ozon", None
    if reason == "access_challenge":
        return "Ozon требует проверки в браузере", None
    if reason in ("pickup_restore_failed","pickup_changed","pickup_unverified","region_mismatch"):
        return "Проверьте московский ПВЗ", None
    if reason in ("http_denied", "access_unconfirmed"):
        label = {"http_denied:429":"Лимит Ozon (429)", "http_denied:403":"Отказ Ozon (403)"}
        return label.get(status, "Доступ не подтверждён"), 1800 * 2**min(attempt-1, 2)
    if reason in ("network_error", "browser_restarted", "browser_error", "tab_closed","offline"):
        if status.startswith("http_error:"):
            if status.split(":")[-1] not in ("500","501","502","503","504"):
                return "Ошибка HTTP " + status.split(":")[-1], None
            return "Ошибка сервера " + status.split(":")[-1], 600 * attempt
        if status == "load_timeout":
            return "Страница не загрузилась вовремя", 300 * attempt
        if reason in ("browser_restarted","browser_error","tab_closed"):
            return "Работа Chrome прервана", 120 * attempt
        return "Нет связи с Ozon", 600 * attempt
    return "", 0


def recovery(con, job_id, report, now):
    rows = report.get("rows") or []
    last = rows[-1] if rows and isinstance(rows[-1], dict) else {}
    status = str(last.get("status",""))
    if not re.fullmatch("[a-z0-9_:]{0,50}", status):
        status = "unknown"
    failed = report.get("pickup_failure")
    stage = failed.get("stage") if isinstance(failed, dict) else None
    reason = report.get("stop_reason")
    attempt = con.execute("SELECT attempt FROM monitor_attempts WHERE job=?", (job_id,)).fetchone()[0]
    label, delay = policy(reason, status, stage, attempt)
    if not label:
        return None
    if delay and attempt > MAX_RETRIES:
        label += ". Исчерпаны три повтора"
        delay = None
    wait = number(report.get("retry_after_seconds"), 10**10) or 0
    until = now + max(delay or 0, wait) if delay or wait else None
    put(con, PAUSE, str(until or 0))
    put(con, REASON, label)
    put(con, HOLD, "" if delay else job_id)
    con.execute("""UPDATE monitor_attempts SET reason=?, paused_at=?, resume_at=?, needs_user=?
                   WHERE job=?""",(label, now, until, int(not delay), job_id))
    if delay:
        put(con, RETRY_JOB, job_id)
        when = datetime.fromtimestamp(until).strftime("%d.%m %H:%M:%S")
        action = f"Пауза {int(until-now)} с. Повтор {attempt} из {MAX_RETRIES} в {when}."
    else:
        put(con, RETRY_JOB, "")
        action = "Автосбор остановлен. Требуется проверка пользователя."
    record_in(con, OZON_CHROME, CHECK, "failed", f"{label}. {action}",
              [f"Обработано карточек: {len(rows)}. Попытка {attempt}."], reference=job_id, now=now)
    return {"title":"Проверка Ozon приостановлена","message":label} if not delay else None


def online():
    # Windows network state, without sending any additional requests.
    import sys
    if sys.platform != "win32":
        return True
    import ctypes
    flags = ctypes.c_ulong()
    try:
        return bool(ctypes.windll.wininet.InternetGetConnectedState(ctypes.byref(flags), 0))
    except (AttributeError, OSError):
        return True

RESTART_UNTIL = "monitor_extension_restart_until"
OPEN_EXTENSIONS_UNTIL = "monitor_open_extensions_page_until"


def can_restart(con):
    return not (active_wb(con) or con.execute(
        "SELECT 1 FROM browser_price_jobs WHERE state IN ('pending','running') LIMIT 1").fetchone())


def request_restart(db, now):
    with db.transaction() as con:
        con.execute("UPDATE settings SET value=value WHERE 0")
        if not can_restart(con):
            return False
        put(con, RESTART_UNTIL, str(now+120))
        return True


def take_restart(db, now):
    """One request for the paired extension, without changing the cooldown or queue."""
    if not db.get_setting(RESTART_UNTIL,""):
        return False
    with db.transaction() as con:
        con.execute("UPDATE settings SET value=value WHERE 0")
        deadline = float(setting(con, RESTART_UNTIL) or 0)
        put(con, RESTART_UNTIL, "")
        if not now <= deadline <= now+120 or not can_restart(con):
            return False
        record_in(con,OZON_CHROME,"Управление расширением","started",
                  "Команда перезапуска передана Ozon Price Monitor.",now=now)
        return True


def request_open_extensions(db, now):
    """Queue a one-shot request: the paired extension opens chrome://extensions/."""
    with db.transaction() as con:
        con.execute("UPDATE settings SET value=value WHERE 0")
        if not can_restart(con):
            return False
        put(con, OPEN_EXTENSIONS_UNTIL, str(now + 120))
        return True


def take_open_extensions(db, now):
    """Consume the open-extensions request; stale or busy requests are ignored."""
    if not db.get_setting(OPEN_EXTENSIONS_UNTIL, ""):
        return False
    with db.transaction() as con:
        con.execute("UPDATE settings SET value=value WHERE 0")
        deadline = float(setting(con, OPEN_EXTENSIONS_UNTIL) or 0)
        put(con, OPEN_EXTENSIONS_UNTIL, "")
        if not now <= deadline <= now + 120 or not can_restart(con):
            return False
        record_in(con, OZON_CHROME, "Управление расширением", "started",
                  "Команда открыть chrome://extensions/ передана Ozon Price Monitor.", now=now)
        return True

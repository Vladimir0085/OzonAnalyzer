"""Cancellation shared across GUI, browser bridge and scheduled worker."""
import json
import time

from .competitor_checks import OZON_SETTING, WB_SETTING
from .demand_schedule import API_RETRY, SCHEDULED


STOP_THROUGH = "competitor_prices_stop_through"
RETRY_JOB = "browser_prices_access_retry"
ACTIVE_WB = "competitor_prices_active_wb"
MARK = "wb_auto_after_ozon:"


def setting(con, name, default=""):
    row = con.execute("SELECT value FROM settings WHERE key=?", (name,)).fetchone()
    return row[0] if row else default


def put(con, key, value):
    con.execute("""INSERT INTO settings(key,value) VALUES(?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (key, value))


def stopped_through(con):
    try:
        return float(setting(con, STOP_THROUGH, "0"))
    except (ValueError, TypeError):
        return 0.0


def latest_stage(con):
    """A stopped cycle must never expose an older job to the worker."""
    if setting(con, WB_SETTING, "1") == "0":
        return None
    if setting(con, OZON_SETTING, "1") != "0":
        # A regular cycle can reuse a fresh 6.007 Seller retry. This does
        # not opt Ozon access retries into a second WB run.
        row = con.execute("""SELECT id,state,reason,updated,created,message,follow_wb FROM browser_price_jobs b
            WHERE reason NOT LIKE 'Повтор%' OR (reason=? AND EXISTS (
                SELECT 1 FROM price_sync_cycles c WHERE c.job_id=b.id AND c.reason=?
                AND c.cancelled=0 AND c.finished_at IS NOT NULL))
            ORDER BY created DESC,rowid DESC LIMIT 1""", (API_RETRY, SCHEDULED)).fetchone()
        if not row or row["state"] not in ("done", "partial", "failed"):
            return None
        job = dict(row)
    else:
        row = con.execute("""SELECT id,started_at,finished_at,cancelled FROM price_sync_cycles WHERE reason NOT LIKE 'Повтор%'
                             ORDER BY id DESC LIMIT 1""").fetchone()
        if not row or row["cancelled"] or row["finished_at"] is None:
            return None
        job = dict(id="cycle:" + str(row["id"]), state="done", reason="cycle",
                   created=row["started_at"], updated=row["finished_at"])
    return job if job["created"] > stopped_through(con) else None


def active_wb(con):
    job_id = setting(con, ACTIVE_WB)
    if job_id:
        try:
            info = json.loads(setting(con, MARK + job_id))
            if info.get("state") == "running" and time.time() - info["heartbeat"] < 180:
                return info
        except (TypeError, ValueError, KeyError, AttributeError):
            pass
    # Stop must stay enabled even between Ozon completion and the WB launch.
    job = latest_stage(con)
    if job and job.get("follow_wb", 1) and time.time() - job["updated"] < 120 and not setting(con, MARK + job["id"]):
        return {"job_id": job["id"], "state": "waiting"}
    return None


def collection_state(db):
    with db.read() as con:
        ozon = con.execute("SELECT 1 FROM browser_price_jobs WHERE state IN ('pending','running') LIMIT 1")
        active = bool(ozon.fetchone())
        if not active:
            active = bool(con.execute("""SELECT 1 FROM price_sync_cycles
                    WHERE finished_at IS NULL AND cancelled=0 AND started_at>? LIMIT 1""",
                    (max(stopped_through(con), time.time() - 7200),)).fetchone())
        return active or bool(setting(con, RETRY_JOB)), active_wb(con)

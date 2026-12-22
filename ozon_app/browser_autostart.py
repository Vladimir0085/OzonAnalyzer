"""Автоматический запуск Chrome для ожидающего задания мониторинга цен."""
from __future__ import annotations

import time

from .browser_prices import LAST_SEEN, access_pause_until
from .chrome_links import ChromeLinkError, open_monitoring_in_chrome


LAUNCH_RETRY_SECONDS = 600


def launch_pending_chrome(db, *, now=None, launcher=None) -> str:
    """Open one local startup tab if the paired extension is offline."""
    now = time.time() if now is None else now
    launcher = open_monitoring_in_chrome if launcher is None else launcher
    try:
        seen = float(db.get_setting(LAST_SEEN, '0'))
    except (TypeError, ValueError):
        seen = 0
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        if access_pause_until(con, now):
            return "paused"
        if seen and 0 <= now - seen < 150:
            return "connected"
        if con.execute("SELECT 1 FROM browser_price_jobs WHERE state='running'").fetchone():
            return "none"
        row = con.execute("SELECT id FROM browser_price_jobs WHERE state='pending' ORDER BY created LIMIT 1").fetchone()
        if row is None:
            return "none"
        job_id = row["id"]
        attempt = con.execute("SELECT attempted_at,outcome FROM browser_price_launches WHERE job_id=?", (job_id,)).fetchone()
        if attempt is not None:
            if attempt["outcome"] == "started":
                return "already_started"
            if now - float(attempt["attempted_at"]) < LAUNCH_RETRY_SECONDS:
                return "cooldown"
        try:
            launcher(job_id)
        except (ChromeLinkError, OSError, ValueError) as exc:
            outcome, detail = "error", str(exc)[:300]
        except Exception:
            outcome, detail = "error", "Не удалось автоматически открыть Google Chrome."
        else:
            outcome, detail = "started", ""
        con.execute("""INSERT INTO browser_price_launches(job_id,attempted_at,outcome,detail) VALUES(?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET attempted_at=excluded.attempted_at,
                outcome=excluded.outcome,detail=excluded.detail""", (job_id, now, outcome, detail))
    return outcome


def launch_pending_for_home(home, *, launcher=None) -> str:
    """Вызывается фоновым работником: открыть Chrome для очереди этого профиля."""
    from .demand_schedule import read_json
    from .service import AppService
    from pathlib import Path
    profile = read_json(Path(home) / "schedule.json")
    if not profile or not profile.get("plan", {}).get("enabled") or not profile.get("plan", {}).get("background"):
        return "disabled"
    root = Path(profile["target"][1])
    if not (root / "ozpriceanalyzer.sqlite3").is_file():
        return "unavailable"
    return launch_pending_chrome(AppService(root).db, launcher=launcher)

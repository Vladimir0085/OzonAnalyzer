"""Автоматический запуск Chrome для ожидающего задания мониторинга цен."""
from __future__ import annotations

import json
import time

from .chrome_links import ChromeLinkError, open_in_chrome


LAUNCH_RETRY_SECONDS = 600


def pending_job_url(con):
    """URL первой карточки ожидающего задания; только чтение."""
    row = con.execute("SELECT id,items FROM browser_price_jobs WHERE state='pending' ORDER BY created LIMIT 1").fetchone()
    if row is None:
        return None, None
    try:
        items = json.loads(row["items"])
        for item in items:
            if isinstance(item, dict) and item.get("url"):
                return row["id"], str(item["url"])
    except (TypeError, ValueError, KeyError):
        pass
    return row["id"], None


def launch_pending_chrome(db, *, now=None, launcher=None) -> str:
    """Один раз с паузой открыть Chrome для pending-задания.

    Возвращает ``none`` / ``cooldown`` / ``started`` / ``error``. Факт попытки
    сохраняется, чтобы повторные тики работника не множили вкладки и окна.
    """
    now = time.time() if now is None else now
    launcher = open_in_chrome if launcher is None else launcher
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        job_id, url = pending_job_url(con)
        if job_id is None:
            return "none"
        attempt = con.execute("SELECT attempted_at FROM browser_price_launches WHERE job_id=?", (job_id,)).fetchone()
        if attempt is not None and now - float(attempt["attempted_at"]) < LAUNCH_RETRY_SECONDS:
            return "cooldown"
    if not url:
        outcome, detail = "error", "В задании нет ссылки на карточку Ozon."
    else:
        try:
            launcher(url)
        except (ChromeLinkError, OSError, ValueError) as exc:
            outcome, detail = "error", str(exc)[:300]
        except Exception:
            outcome, detail = "error", "Не удалось автоматически открыть Google Chrome."
        else:
            outcome, detail = "started", ""
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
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

"""Автоматический запуск Chrome для ожидающего задания мониторинга цен."""
from __future__ import annotations

import json
import time

from .chrome_links import ChromeLinkError, chrome_process_ids, close_chrome_tree, open_in_chrome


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


def launch_pending_chrome(db, *, now=None, launcher=None, chrome_probe=None) -> str:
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
    owner_pid = None
    if not url:
        outcome, detail = "error", "В задании нет ссылки на карточку Ozon."
    else:
        try:
            probe = chrome_probe or chrome_process_ids
            try:
                already_running = probe()
            except Exception:
                already_running = None
            # None means unknown: do not claim ownership of a browser that might be user's.
            had_chrome = already_running is None or bool(already_running)
            process = launcher(url)
            pid = getattr(process, "pid", None)
            poll = getattr(process, "poll", None)
            alive = bool(callable(poll) is False or poll() is None)
            if not had_chrome and alive and type(pid) is int and pid > 0:
                owner_pid = pid
        except (ChromeLinkError, OSError, ValueError) as exc:
            outcome, detail = "error", str(exc)[:300]
        except Exception:
            outcome, detail = "error", "Не удалось автоматически открыть Google Chrome."
        else:
            outcome, detail = "started", ""
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        con.execute("""INSERT INTO browser_price_launches(job_id,attempted_at,outcome,detail,owner_pid) VALUES(?,?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET attempted_at=excluded.attempted_at,
                outcome=excluded.outcome,detail=excluded.detail,
                owner_pid=COALESCE(excluded.owner_pid,browser_price_launches.owner_pid),
                closed_at=CASE WHEN excluded.owner_pid IS NOT NULL THEN NULL ELSE browser_price_launches.closed_at END,
                close_detail=CASE WHEN excluded.owner_pid IS NOT NULL THEN '' ELSE browser_price_launches.close_detail END""",
            (job_id, now, outcome, detail, owner_pid))
    return outcome


def close_finished_chrome(db, *, now=None, closer=None) -> list[tuple[str, bool, str]]:
    """Закрыть Chrome, который ОА запустил сам, после терминального задания Ozon.

    Запущенный пользователем Chrome не имеет owner_pid и никогда не закрывается.
    """
    now = time.time() if now is None else now
    closer = closer or close_chrome_tree
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        rows = con.execute(
            """SELECT l.job_id,l.owner_pid FROM browser_price_launches AS l
               JOIN browser_price_jobs AS j ON j.id=l.job_id
               WHERE l.owner_pid IS NOT NULL AND l.closed_at IS NULL
                 AND j.state IN ('done','partial','failed') ORDER BY l.attempted_at"""
        ).fetchall()
    results = []
    for row in rows:
        job_id, pid = row["job_id"], int(row["owner_pid"])
        try:
            ok, detail = closer(pid)
        except Exception as exc:
            ok, detail = False, f"Ошибка закрытия Chrome: {type(exc).__name__}."
        with db.transaction() as con:
            con.execute("UPDATE browser_price_launches SET closed_at=?,close_detail=? WHERE job_id=?",
                        (now, str(detail)[:300], job_id))
        results.append((job_id, bool(ok), str(detail)))
    return results


def close_finished_for_home(home, *, now=None, closer=None) -> list[tuple[str, bool, str]]:
    """Вызывается фоновым работником: закрыть только Chrome, запущенный ОА."""
    from .demand_schedule import read_json
    from .service import AppService
    from pathlib import Path
    profile = read_json(Path(home) / "schedule.json")
    if not profile:
        return []
    root = Path(profile["target"][1])
    if not (root / "ozpriceanalyzer.sqlite3").is_file():
        return []
    return close_finished_chrome(AppService(root).db, now=now, closer=closer)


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

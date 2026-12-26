"""Автоматический запуск Chrome для ожидающего задания мониторинга цен."""
from __future__ import annotations

import time

from .browser_prices import LAST_SEEN, access_pause_until, queue_access_retry, preserve_progress
from .competitor_stop import setting, put, active_wb
from . import monitor_health as health
from .chrome_links import ChromeLinkError, monitoring_start_url, open_monitoring_in_chrome
from .chrome_process import chrome_process_ids, launch_automation_chrome, is_automation_browser, request_graceful_close
from .marketplace_journal import OZON_CHROME, record_in


LAUNCH_RETRY_SECONDS = 600


def launch_pending_chrome(db, *, now=None, launcher=None, chrome_probe=None) -> str:
    """Open one local startup tab if the paired extension is offline."""
    now = time.time() if now is None else now
    launcher_is_default = launcher is None
    queue_access_retry(db, now=now)
    launcher = ((lambda job: launch_automation_chrome(monitoring_start_url(job)))
                if launcher is None else launcher)
    try:
        seen = float(db.get_setting(LAST_SEEN, '0'))
    except (TypeError, ValueError):
        seen = 0
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        if access_pause_until(con, now) or setting(con, health.HOLD):
            return "paused"
        row = con.execute("""SELECT id,state,created,updated FROM browser_price_jobs
            WHERE state IN ('pending','running') ORDER BY state DESC,created LIMIT 1""").fetchone()
        if row is None:
            return "connected" if seen and 0 <= now-seen < 150 else "none"
        if active_wb(con):
            return "waiting_wb"
        job_id = row["id"]
        health.register(con, job_id, row["created"])
        attempt = con.execute("SELECT attempted_at,outcome,owner_pid FROM browser_price_launches WHERE job_id=?", (job_id,)).fetchone()
        health_row = con.execute("SELECT * FROM monitor_attempts WHERE job=?", (job_id,)).fetchone()
        if chrome_probe is None and launcher_is_default and not health.online():
            if health_row["reason"] != "Нет подключения к интернету":
                con.execute("UPDATE monitor_attempts SET reason=? WHERE job=?", ("Нет подключения к интернету",job_id))
                record_in(con,OZON_CHROME,health.CHECK,"skipped","Ожидаем восстановления интернета.",reference=job_id,now=now)
            return "offline"
        if health_row["reason"] == "Нет подключения к интернету":
            con.execute("UPDATE monitor_attempts SET reason='' WHERE job=?", (job_id,))
            record_in(con,OZON_CHROME,health.CHECK,"started","Подключение восстановлено.",reference=job_id,now=now)
        # Older extensions send only a final report. Their authenticated status
        # requests are a heartbeat, even if the scan takes more than seven minutes.
        legacy = row["state"] == "running" and setting(con,"browser_supports_progress") == "0"
        if seen and 0 <= now - seen < 150 and (now-row["updated"] < 420 or legacy):
            return "connected"
        if attempt:
            elapsed = now - max(attempt["attempted_at"], row["updated"])
            owner = attempt["owner_pid"]
            if attempt["outcome"] == "started" and not owner and not launcher_is_default:
                return "already_started" if row["state"] == "pending" else "none"
            if attempt["outcome"] == "started" and elapsed < 180:
                return "already_started"
            if attempt["outcome"] != "started" and elapsed < LAUNCH_RETRY_SECONDS:
                return "cooldown"
            if health_row["retries"] >= 3:
                put(con, health.HOLD, job_id)
                put(con, health.REASON, "Нет ответа расширения после трёх перезапусков")
                con.execute("UPDATE monitor_attempts SET needs_user=1,paused_at=?,reason=? WHERE job=?",
                            (now, setting(con,health.REASON),job_id))
                preserve_progress(con,job_id,now)
                con.execute("UPDATE browser_price_jobs SET state='failed',updated=?,message=? WHERE id=?",
                            (now,setting(con,health.REASON),job_id))
                record_in(con,OZON_CHROME,health.CHECK,"failed",setting(con,health.REASON),reference=job_id,now=now)
                if launcher_is_default:
                    from .price_update_notifications import deliver_async
                    deliver_async(db,job_id,"Сбор цен Ozon приостановлен",setting(con,health.REASON))
                return "paused"
            if owner:
                live = (chrome_probe or chrome_process_ids)()
                if live is None:
                    return "already_started"
                if owner in live:
                    if elapsed < 420 or not launcher_is_default:
                        return "already_started"
                    if not is_automation_browser(owner):
                        return "already_started"
                    con.execute("UPDATE monitor_attempts SET retries=retries+1 WHERE job=?", (job_id,))
                    request_graceful_close(owner)
                    con.execute("UPDATE browser_price_launches SET attempted_at=? WHERE job_id=?", (now-150,job_id))
                    return "closing"
            con.execute("UPDATE monitor_attempts SET retries=retries+1 WHERE job=?", (job_id,))
            record_in(con,OZON_CHROME,health.CHECK,"started","Восстановление связи с Chrome. Попытка "+
                      str(health_row["retries"]+1)+" из 3.",reference=job_id,now=now)
        elif row["state"] == "running" and now-row["updated"] < 180:
            return "none"
        owner_pid = None
        try:
            probe = chrome_probe or chrome_process_ids
            try:
                existing = probe()
            except Exception:
                existing = None
            had_chrome = existing is None or bool(existing)
            process = launcher(job_id)
            pid = getattr(process, "pid", None)
            poll = getattr(process, "poll", None)
            alive = not callable(poll) or poll() is None
            if alive and type(pid) is int and pid > 0 and (not had_chrome or is_automation_browser(pid)):
                owner_pid = pid
        except (ChromeLinkError, OSError, ValueError) as exc:
            outcome, detail = "error", str(exc)[:300]
        except Exception:
            outcome, detail = "error", "Не удалось автоматически открыть Google Chrome."
        else:
            outcome, detail = "started", ""
        con.execute("""INSERT INTO browser_price_launches(job_id,attempted_at,outcome,detail,owner_pid) VALUES(?,?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET attempted_at=excluded.attempted_at,
                outcome=excluded.outcome,detail=excluded.detail,
                owner_pid=COALESCE(excluded.owner_pid,browser_price_launches.owner_pid),
                closed_at=CASE WHEN excluded.owner_pid IS NOT NULL THEN NULL ELSE browser_price_launches.closed_at END,
                close_detail=CASE WHEN excluded.owner_pid IS NOT NULL THEN '' ELSE browser_price_launches.close_detail END""",
            (job_id, now, outcome, detail, owner_pid))
        record_in(con, OZON_CHROME, "Автозапуск Chrome", "started" if outcome == "started" else "failed",
                  "Chrome запущен. Ожидаем подключения расширения." if outcome == "started" else detail,
                  reference=job_id, now=now)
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

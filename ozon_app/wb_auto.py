"""Automatic WB collection immediately after the scheduled Ozon browser check."""
from __future__ import annotations

import datetime
import json
import time

from . import wb_prices as wb
from .chrome_process import chrome_process_ids, launch_automation_chrome, request_graceful_close
from .marketplace_journal import OZON_CHROME, WB_CHROME, outcome, record, record_in, rub
from .wb_chrome import WbOutOfStock

from .competitor_stop import ACTIVE_WB, MARK, latest_stage, put, setting, stopped_through


def _mark(db, job_id, payload):
    payload["heartbeat"] = time.time()
    with db.transaction() as con:
        put(con, MARK + job_id, json.dumps(payload, ensure_ascii=False))
        if payload["state"] != "running":
            con.execute("UPDATE settings SET value='' WHERE key=? AND value=?", (ACTIVE_WB, job_id))


def _claim(db, job, result):
    with db.transaction() as con:
        con.execute("UPDATE settings SET value=value WHERE 0")
        if job.get("state") == "cancelled" or job.get("created", time.time()) <= stopped_through(con):
            return False
        if setting(con, MARK + job["id"]):
            return False
        if job.get("created") is not None:
            latest = latest_stage(con)
            if not latest or latest["id"] != job["id"]:
                return False
        result["heartbeat"] = time.time()
        put(con, ACTIVE_WB, job["id"])
        put(con, MARK + job["id"], json.dumps(result, ensure_ascii=False))
        return True


def collect_wb_for_job(db, job, *, collector=None, launcher=None, probe=None, closer=None,
                       clock=None, nm_ids=None):
    """Collect active WB cards (optionally just requested IDs) in an OA-owned Chrome."""
    clock = clock or (lambda: datetime.datetime.now().astimezone())
    from .wb_chrome import collect_card, wait_for_automation_chrome
    launcher = launcher or launch_automation_chrome
    probe = probe or chrome_process_ids
    closer = closer or request_graceful_close
    cards = {}
    requested = None if nm_ids is None else {str(value) for value in nm_ids}
    for card in wb.cards_for_collection(db, now=clock()):
        nm_id = str(card["nm_id"])
        if requested is None or nm_id in requested:
            cards.setdefault(nm_id, card)
    result = dict(job_id=job["id"], state="running", total=len(cards), saved=0, unavailable=0, errors=[],
                  started_at=clock().isoformat(timespec="seconds"), closed="")
    if not _claim(db, job, result):
        return None
    started = job.get("created", result["heartbeat"])

    def cancelled():
        with db.read() as con:
            return started <= stopped_through(con)

    def check_stop():
        if cancelled():
            raise InterruptedError("Остановлено пользователем.")

    if not cards:
        result["state"] = "empty"
        _mark(db, job["id"], result)
        record(db, WB_CHROME, "Автопроверка цен", "skipped", "Нет активных карточек WB.", reference=job["id"])
        return result
    record(db, WB_CHROME, "Автопроверка цен", "started", f"Карточек в задании: {len(cards)}.",
           reference=job["id"])
    card_results = {}
    stage_pid = None
    prior_close = None
    try:
        # WB always uses its own clean Chrome profile/window. It must not depend on
        # restored tabs of the user's Chrome and must not touch its windows.
        with db.read() as con:
            prior = con.execute("SELECT owner_pid FROM browser_price_launches WHERE job_id=?", (job["id"],)).fetchone()
        prior_pid = int(prior["owner_pid"]) if prior and prior["owner_pid"] else None
        existing = probe() if prior_pid else set()
        check_stop()
        if prior_pid and (existing is None or prior_pid in existing):
            prior_close = closer(prior_pid)
            result["restart_after_ozon"] = prior_close[1]
            if not prior_close[0]:
                raise RuntimeError("Проверка WB не запущена. " + prior_close[1])
        with db.transaction() as con:
            # Serialize the Chrome launch with the stop button, just like Ozon.
            con.execute("UPDATE settings SET value=value WHERE 0")
            if started <= stopped_through(con):
                raise InterruptedError
            process = launcher("about:blank")
        pid = getattr(process, "pid", None)
        if type(pid) is int and pid > 0:
            stage_pid = pid
        if collector is None:
            wait_for_automation_chrome(stage_pid, cancelled=cancelled)
        for nm_id, card in cards.items():
            for attempt in range(3):
                check_stop()
                try:
                    if collector is None:
                        quote = collect_card(nm_id, str(card["url"]), process_id=stage_pid, cancelled=cancelled)
                    else:
                        quote = collector(nm_id, str(card["url"]), process_id=stage_pid)
                    check_stop()
                    wb.record_price(db, quote.nm_id, quote.wallet_kopecks,
                                    regular_kopecks=quote.no_wallet_kopecks,
                                    checked_at=clock().isoformat(timespec="seconds"),
                                    region=quote.region, payment="WB Кошелёк",
                                    source="Chrome WB", comment=f"Карточка WB: {quote.name}"[:200])
                    result["saved"] += 1
                    card_results[nm_id] = (f"WB {nm_id} · {quote.name} · {quote.region}: "
                                           f"с Кошельком {rub(quote.wallet_kopecks)}; "
                                           f"без Кошелька {rub(quote.no_wallet_kopecks)}.")
                    break
                except InterruptedError:
                    raise
                except WbOutOfStock as exc:
                    check_stop()
                    wb.record_unavailable(db, nm_id, clock().isoformat(timespec="seconds"))
                    result["unavailable"] += 1
                    card_results[nm_id] = f"WB {nm_id} · {card['name']}: {exc}"
                    break
                except Exception as exc:
                    check_stop()
                    text = str(exc)
                    transient = not text.strip() or text.strip() == "None" or "не подтвердил новую вкладку" in text
                    # Первая неудача после холодного старта часто бывает из-за
                    # ещё не загруженной страницы/недоступного элемента UIA.
                    if attempt == 0 or (attempt < 2 and transient):
                        time.sleep(1.0)
                        continue
                    reason = text.strip() if text.strip() not in ("", "None") else "Chrome не вернул результат."
                    card_results[nm_id] = f"WB {nm_id}: {reason}"
                    result["errors"].append(card_results[nm_id])
                    break
            _mark(db, job["id"], result)
        result["state"] = "done" if not result["errors"] else "partial"
    except InterruptedError:
        result["state"] = "cancelled"
    except Exception as exc:
        result["state"] = "failed"
        result["errors"].append(str(exc))
    finally:
        with db.read() as con:
            launch = con.execute("SELECT owner_pid FROM browser_price_launches WHERE job_id=?", (job["id"],)).fetchone()
        owner = int(launch["owner_pid"]) if launch and launch["owner_pid"] else None
        close_pid = stage_pid or owner
        alive = probe()
        ok = False
        if prior_close is not None and not stage_pid:
            ok, result["closed"] = prior_close
        elif close_pid and (alive is None or close_pid in alive):
            ok, detail = closer(close_pid)
            result["closed"] = detail
            if ok:
                db.set_setting("wb_auto_closed:" + job["id"], "1")
        elif close_pid:
            ok = True
            result["closed"] = "Chrome уже завершён."
        else:
            result["closed"] = "Chrome был открыт пользователем — оставлен открытым."
        if close_pid:
            with db.transaction() as con:
                con.execute("UPDATE browser_price_launches SET owner_pid=?,closed_at=?,close_detail=? WHERE job_id=?",
                            (close_pid, time.time() if ok else None, result["closed"][:300], job["id"]))
        result["finished_at"] = clock().isoformat(timespec="seconds")
        if cancelled():
            result["state"] = "cancelled"
        unprocessed = ("остановлено пользователем" if result["state"] == "cancelled" else
                       result["errors"][-1] if result["state"] == "failed" and result["errors"] else "проверка прервана")
        details = [card_results.get(nm_id, f"WB {nm_id}: не проверена. {unprocessed}") for nm_id in cards]
        if result["closed"]:
            details.append(result["closed"])
        status = outcome(result["saved"], result["total"])
        if result["unavailable"] and not result["errors"] and not result["saved"]:
            status = "unavailable"
        summary = f"Получено: {result['saved']} из {result['total']}. Не получено: {result['total'] - result['saved']}."
        if result["unavailable"]:
            summary += f" Нет в наличии: {result['unavailable']}."
        if result["state"] == "cancelled":
            status = "cancelled"
            summary = (f"Остановлено пользователем. Сохранено цен: {result['saved']} из {result['total']}. "
                       f"Не проверено: {result['total'] - len(card_results)}.")
        record(db, WB_CHROME, "Автопроверка цен", status, summary,
               details, reference=job["id"])
        result["errors"] = result["errors"][:20]
        _mark(db, job["id"], result)
    return result


def auto_wb_after_ozon(db, **kwargs):
    """Run at most once for each terminal, non-retry Ozon browser job."""
    with db.read() as con:
        job = latest_stage(con)
        if job is None or not job.get("follow_wb", 1) or setting(con, MARK + job["id"]):
            return None
    return collect_wb_for_job(db, job, **kwargs)


def auto_wb_after_ozon_for_home(home, **kwargs):
    from pathlib import Path
    from .demand_schedule import read_json
    from .service import AppService
    profile = read_json(Path(home) / "schedule.json")
    if not profile or not profile.get("plan", {}).get("enabled") or not profile.get("plan", {}).get("background"):
        return None
    root = Path(profile["target"][1])
    if not (root / "ozpriceanalyzer.sqlite3").is_file():
        return None
    db = AppService(root).db
    result = auto_wb_after_ozon(db, **kwargs)
    if result is None:
        close_orphaned_ozon_chrome(db)
    return result


def close_orphaned_ozon_chrome(db):
    """Close OA-owned automation Chrome after terminal Ozon when WB is not run.

    This covers retry jobs (reason «Повтор…»), disabled WB, and other cases
    where the WB stage intentionally does not start. Never closes a user Chrome:
    only owner_pid recorded for the automation-profile launch.
    """
    with db.read() as con:
        if con.execute("SELECT 1 FROM browser_price_jobs WHERE state IN ('pending','running') LIMIT 1").fetchone():
            return None
        job = con.execute("""SELECT id,state,reason,updated FROM browser_price_jobs
            WHERE state IN ('done','partial','failed','cancelled') ORDER BY updated DESC,created DESC LIMIT 1""").fetchone()
        if job is None:
            return None
        launch = con.execute("SELECT owner_pid,closed_at,close_detail FROM browser_price_launches WHERE job_id=?",
                             (job["id"],)).fetchone()
        if setting(con, ACTIVE_WB):
            return None
    if not launch or not launch["owner_pid"] or launch["closed_at"] is not None or launch["close_detail"]:
        return None
    pid = int(launch["owner_pid"])
    ok, detail = request_graceful_close(pid)
    with db.transaction() as con:
        saved = con.execute("""UPDATE browser_price_launches SET closed_at=?,close_detail=?
            WHERE job_id=? AND owner_pid=? AND closed_at IS NULL AND close_detail=''""",
            (time.time() if ok else None, detail[:300], job["id"], pid))
        if saved.rowcount:
            record_in(con, OZON_CHROME, "Закрытие служебного Chrome",
                      "success" if ok else "failed", detail, reference=job["id"])
    return detail

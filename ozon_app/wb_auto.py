"""Automatic WB collection immediately after the scheduled Ozon browser check."""
from __future__ import annotations

import datetime
import json
import time

from . import wb_prices as wb
from .chrome_process import chrome_process_ids, launch_automation_chrome, request_graceful_close, restart_after_ozon
from .competitor_checks import ozon_enabled, wb_enabled
from .marketplace_journal import WB_CHROME, outcome, record, rub

MARK = "wb_auto_after_ozon:"
TERMINAL = ("done", "partial", "failed")


def _job(db):
    with db.read() as con:
        row = con.execute("""SELECT id,state,reason,updated,message FROM browser_price_jobs
            WHERE state IN ('done','partial','failed') AND reason NOT LIKE 'Повтор%'
            ORDER BY updated DESC,created DESC LIMIT 1""").fetchone()
        return dict(row) if row else None


def _mark(db, job_id, payload):
    db.set_setting(MARK + job_id, json.dumps(payload, ensure_ascii=False))


def collect_wb_for_job(db, job, *, collector=None, launcher=None, probe=None, closer=None,
                       clock=None):
    """Collect every active WB card once and softly close only an OA-owned Chrome."""
    clock = clock or (lambda: datetime.datetime.now().astimezone())
    collector = collector or __import__("ozon_app.wb_chrome", fromlist=["collect_card"]).collect_card
    launcher = launcher or launch_automation_chrome
    probe = probe or chrome_process_ids
    closer = closer or request_graceful_close
    cards = {}
    for card in wb.cards(db):
        if card["active"]:
            cards.setdefault(str(card["nm_id"]), card)
    result = dict(job_id=job["id"], state="running", total=len(cards), saved=0, errors=[],
                  started_at=clock().isoformat(timespec="seconds"), closed="")
    _mark(db, job["id"], result)
    if not cards:
        result["state"] = "empty"
        _mark(db, job["id"], result)
        record(db, WB_CHROME, "Автопроверка цен", "skipped", "Нет активных карточек WB.", reference=job["id"])
        return result
    record(db, WB_CHROME, "Автопроверка цен", "started", f"Карточек в задании: {len(cards)}.",
           reference=job["id"])
    card_results = {}
    stage_pid = None
    try:
        # WB always uses its own clean Chrome profile/window. It must not depend on
        # restored tabs of the user's Chrome and must not touch its windows.
        with db.read() as con:
            prior = con.execute("SELECT owner_pid FROM browser_price_launches WHERE job_id=?", (job["id"],)).fetchone()
        prior_pid = int(prior["owner_pid"]) if prior and prior["owner_pid"] else None
        already_alive = bool(prior_pid and prior_pid in (probe() or set()))
        if already_alive:
            # После успешного Ozon окно остаётся, но UIA-провайдер уже может
            # быть неработоспособен. Перезапускаем только наш automation Chrome.
            result["restart_after_ozon"] = restart_after_ozon(prior_pid)
        process = launcher("about:blank")
        pid = getattr(process, "pid", None)
        if type(pid) is int and pid > 0:
            stage_pid = pid
        time.sleep(3)
        for nm_id, card in cards.items():
            for attempt in range(3):
                try:
                    quote = collector(str(nm_id), str(card["url"]), process_id=stage_pid)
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
                except Exception as exc:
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
    except Exception as exc:
        result["state"] = "failed"
        result["errors"].append(str(exc))
    finally:
        with db.read() as con:
            launch = con.execute("SELECT owner_pid FROM browser_price_launches WHERE job_id=?", (job["id"],)).fetchone()
        owner = int(launch["owner_pid"]) if launch and launch["owner_pid"] else None
        close_pid = stage_pid or owner
        alive = probe() or set()
        if close_pid and close_pid in alive:
            ok, detail = closer(close_pid)
            result["closed"] = detail
            if ok:
                db.set_setting("wb_auto_closed:" + job["id"], "1")
        elif close_pid:
            result["closed"] = "Chrome уже завершён."
        else:
            result["closed"] = "Chrome был открыт пользователем — оставлен открытым."
        # Если фоновый Ozon сам запустил обычный Chrome, после WB его также
        # можно закрыть штатно; заранее открытый пользователем не имеет owner.
        if owner and owner != close_pid and owner in alive:
            closer(owner)
        if stage_pid and stage_pid in (probe() or set()):
            with db.transaction() as con:
                con.execute("UPDATE browser_price_launches SET owner_pid=? WHERE job_id=?", (stage_pid, job["id"]))
        if close_pid:
            with db.transaction() as con:
                con.execute("UPDATE browser_price_launches SET closed_at=?,close_detail=? WHERE job_id=?",
                            (time.time(), result["closed"][:300], job["id"]))
        result["finished_at"] = clock().isoformat(timespec="seconds")
        unprocessed = result["errors"][-1] if result["state"] == "failed" and result["errors"] else "проверка прервана"
        details = [card_results.get(nm_id, f"WB {nm_id}: не проверена. {unprocessed}") for nm_id in cards]
        if result["closed"]:
            details.append(result["closed"])
        record(db, WB_CHROME, "Автопроверка цен", outcome(result["saved"], result["total"]),
               f"Получено: {result['saved']} из {result['total']}. Не получено: {result['total'] - result['saved']}.",
               details, reference=job["id"])
        result["errors"] = result["errors"][:20]
        _mark(db, job["id"], result)
    return result


def auto_wb_after_ozon(db, **kwargs):
    """Run at most once for each terminal, non-retry Ozon browser job."""
    if not wb_enabled(db):
        return None
    if ozon_enabled(db):
        job = _job(db)
    else:
        # Ozon competitor checks are disabled: WB still follows our own prices
        # refresh once the Seller API cycle has finished, without opening Ozon.
        with db.read() as con:
            row = con.execute("""SELECT id,finished_at FROM price_sync_cycles
                WHERE finished_at IS NOT NULL ORDER BY finished_at DESC,id DESC LIMIT 1""").fetchone()
        job = dict(id="cycle:" + str(row["id"]), state="done", reason="cycle", updated=row["finished_at"]) if row else None
    if job is None:
        return None
    marker = db.get_setting(MARK + job["id"], "")
    if marker:
        try:
            old = json.loads(marker)
            if old.get("state") in ("done", "partial", "empty"):
                return None
            if old.get("state") == "running":
                return None
            # failed: один повтор после исправления/сбоя допустим.
        except (ValueError, TypeError):
            pass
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
    return auto_wb_after_ozon(AppService(root).db, **kwargs)

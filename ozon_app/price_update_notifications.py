"""Уведомление Windows об успешном обновлении публичных цен через Chrome."""
from __future__ import annotations

import threading
import time

from .windows_notifications import notify_windows


def success_notification(items, accepted_count: int) -> dict | None:
    """Текст по составу реально завершённого успешно задания, без ложного «все цены»."""
    if not isinstance(items, list) or not items:
        return None
    expected = len(items)
    if accepted_count != expected:
        return None
    competitor_ids = set()
    own_ids = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("product_id") or "")
        mappings = item.get("mappings")
        roles = {m.get("role") for m in mappings if isinstance(m, dict)} if isinstance(mappings, list) else set()
        if "competitor" in roles or not roles:
            competitor_ids.add(pid)
        if "own" in roles:
            own_ids.add(pid)
    if not competitor_ids and not own_ids:
        return None
    if competitor_ids and not own_ids:
        if expected == 1:
            title, message = "Цена конкурента подтверждена", "Цена конкурента на Ozon подтверждена: 1 из 1."
        else:
            title, message = "Цены конкурентов успешно обновлены", f"Подтверждено московских цен конкурентов: {accepted_count} из {expected}."
    elif own_ids and not competitor_ids:
        if expected == 1:
            title, message = "Наша карточка проверена", "Наша цена на Ozon подтверждена: 1 из 1."
        else:
            title, message = "Наши цены на Ozon успешно обновлены", f"Подтверждено наших цен: {accepted_count} из {expected}."
    else:
        title = "Цены Ozon успешно обновлены"
        message = f"Цены конкурентов и наших карточек подтверждены: {accepted_count} из {expected}."
    return {"title": title, "message": message}


def _claim(db, job_id, title, message, now):
    """Атомарно пометить попытку уведомления; True только для первого вызова job_id."""
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        cursor = con.execute(
            "INSERT OR IGNORE INTO browser_price_notifications(job_id,notified_at,delivered,title,message) VALUES(?,?,?,?,?)",
            (job_id, now, -1, title, message),
        )
        return cursor.rowcount == 1


def deliver_price_update_notification(db, job_id, title, message, *, notifier=None, now=None) -> bool:
    """Доставить один раз; отметка в БД переживает перезапуск и повторный finish."""
    now = time.time() if now is None else now
    if not _claim(db, job_id, title, message, now):
        return False
    delivered = False
    try:
        sender = notify_windows if notifier is None else notifier
        delivered = bool(sender(title, message))
    except Exception:
        delivered = False
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        con.execute("UPDATE browser_price_notifications SET delivered=? WHERE job_id=?",
                    (1 if delivered else 0, job_id))
    return delivered


def deliver_async(db, job_id, title, message, *, notifier=None, now=None) -> threading.Thread:
    """Не задерживать HTTP-ответ расширению на время запуска PowerShell."""
    thread = threading.Thread(
        target=deliver_price_update_notification,
        args=(db, job_id, title, message),
        kwargs={"notifier": notifier, "now": now},
        daemon=True, name="oa-price-notification",
    )
    thread.start()
    return thread

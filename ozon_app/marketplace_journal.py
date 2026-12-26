"""Persistent exchange history shared by the UI and background workers."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time


OZON_API = "Ozon Seller API"
OZON_CHROME = "Ozon · Chrome"
WB_CHROME = "WB · Chrome"
SOURCES = (OZON_API, OZON_CHROME, WB_CHROME)
STATUS_LABELS = {
    "started": "Начато", "success": "Выполнено", "partial": "Частично",
    "empty": "Пустой ответ", "failed": "Ошибка", "cancelled": "Отменено",
    "skipped": "Пропущено", "unknown": "Не подтверждено",
    "unavailable": "Нет в наличии",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS marketplace_events (
    id INTEGER PRIMARY KEY,
    happened_at REAL NOT NULL,
    source TEXT NOT NULL,
    operation TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    details TEXT NOT NULL,
    reference TEXT NOT NULL,
    technical INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS marketplace_events_source_id
    ON marketplace_events (source, id DESC);
"""
_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_SECRET = re.compile(
    r'\b(?:api[-_ ]?key|authorization|access[-_ ]?token|token|client[-_ ]?id)\b["\']?\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+',
    re.IGNORECASE,
)


def safe_text(value, limit=700):
    text = " ".join(str(value).split())
    return _SECRET.sub("[скрыто]", _URL.sub("[ссылка скрыта]", text))[:limit]


def record_in(con, source, operation, status, summary, details=(), *, reference="", now=None, technical=False):
    rows = json.dumps([safe_text(row) for row in details], ensure_ascii=False)
    con.execute(
        """INSERT INTO marketplace_events(happened_at,source,operation,status,summary,details,reference,technical)
           VALUES(?,?,?,?,?,?,?,?)""",
        (time.time() if now is None else now, source, operation, status, safe_text(summary), rows, reference, technical),
    )


def record(db, source, operation, status, summary, details=(), **kwargs):
    try:
        with db.transaction() as con:
            record_in(con, source, operation, status, summary, details, **kwargs)
    except (sqlite3.Error, OSError):
        # A local logging error cannot turn an accepted price upload into a failed upload.
        logging.getLogger(__name__).error("Не удалось записать событие обмена с площадкой.")


def recent(db, source="", *, limit=300, technical=False, before=None):
    filters, args = [], []
    if not technical:
        filters.append("technical=0")
    if source:
        filters.append("source=?")
        args.append(source)
    if before is not None:
        filters.append("id<?")
        args.append(before)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    with db.read() as con:
        return con.execute("SELECT * FROM marketplace_events" + where + " ORDER BY id DESC LIMIT ?",
                           (*args, limit)).fetchall()


def outcome(saved, requested):
    if not requested:
        return "empty"
    if saved >= requested:
        return "success"
    return "partial" if saved else "failed"


def rub(kopecks):
    return f"{kopecks // 100},{kopecks % 100:02d} ₽" if kopecks is not None else "нет цены"

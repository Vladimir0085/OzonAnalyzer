"""Связь обновления цен/заказов с конкурентной проверкой Chrome и контроль ≤60 минут."""
from __future__ import annotations

from dataclasses import dataclass
import math
import time


MAX_DIFFERENCE_SECONDS = 60 * 60


@dataclass(frozen=True)
class PriceFreshnessSummary:
    cycle_id: int
    reason: str
    job_id: str | None
    job_state: str | None
    own_prices_at: float | None
    competitor_at: float | None
    finished_at: float | None
    difference_seconds: float | None
    warning: bool
    text: str


def begin_cycle(db, client_id: str, reason: str, job_id: str | None, *, now=None) -> int:
    now = time.time() if now is None else now
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        cursor = con.execute(
            "INSERT INTO price_sync_cycles(client_id,reason,started_at,job_id) VALUES(?,?,?,?)",
            (str(client_id), str(reason)[:300], now, job_id),
        )
        return cursor.lastrowid


def finish_cycle(db, cycle_id: int, *, own_prices_at=None, finished_at=None, cancelled=False, reason=None) -> None:
    finished_at = time.time() if finished_at is None else finished_at
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        con.execute(
            "UPDATE price_sync_cycles SET own_prices_at=?,finished_at=?,cancelled=?,reason=COALESCE(?,reason) WHERE id=?",
            (own_prices_at, finished_at, 1 if cancelled else 0, reason, int(cycle_id)),
        )


def link_job(db, cycle_id: int, job_id: str | None) -> None:
    """Привязать Chrome-задание только после успешного получения наших цен."""
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state=state WHERE 0")
        con.execute("UPDATE price_sync_cycles SET job_id=? WHERE id=?", (job_id, int(cycle_id)))


def _minutes(seconds: float) -> str:
    # Вверх до десятых, чтобы 60 мин 1 сек не отображались как «60,0».
    tenths = math.ceil(abs(seconds) / 6)  # 6 секунд = 0,1 минуты
    return f"{tenths / 10:.1f}".replace(".", ",")


def _build(row, job) -> PriceFreshnessSummary:
    job_id = row["job_id"]
    state = job["state"] if job is not None else None
    own_at = row["own_prices_at"]
    competitor_at = job["updated"] if job is not None and state in ("done", "partial", "failed") else None
    finished_at = row["finished_at"]
    difference = abs(competitor_at - own_at) if competitor_at is not None and own_at is not None else None
    warning = False
    if finished_at is None:
        if job_id is None:
            text = "Получаем наши цены и заказы через Ozon Seller API; конкурентный обход Chrome ещё не запускался."
        elif state in ("pending", "running"):
            text = "Наши цены получены; конкурентная проверка Chrome выполняется…"
        elif state == "done":
            text = "Наши цены обновляются; конкурентная проверка уже завершена."
        else:
            text = "Наши цены обновляются; конкурентная проверка Chrome не завершена."
    elif job_id is None:
        if own_at is None:
            warning = True
            text = "ВНИМАНИЕ: наши цены через Ozon Seller API не обновились — обход конкурентных цен через Chrome не запускался."
        else:
            text = "Наши цены получены. Конкурентное задание Chrome не создано (автосбор конкурентных цен может быть отключён)."
    elif row["cancelled"] and state in ("pending", "running"):
        text = "Обновление наших цен остановлено; конкурентная проверка Chrome ещё не завершена."
    elif state in ("pending", "running"):
        warning = True
        if own_at is None:
            text = "ВНИМАНИЕ: наши цены не обновились, а конкурентная проверка Chrome ещё не завершена — одновременно обновить цены не удалось."
        else:
            text = "ВНИМАНИЕ: после обновления наших цен конкурентная проверка Chrome ещё не завершена — задержка увеличивается."
    elif state == "done":
        if own_at is None:
            warning = True
            text = "ВНИМАНИЕ: наши цены не обновились — разницу с конкурентными ценами определить нельзя."
        else:
            text = f"Разница между нашими и конкурентными ценами: {_minutes(difference)} мин."
            if difference is not None and difference > MAX_DIFFERENCE_SECONDS:
                warning = True
                text += " Это больше 60 минут."
    elif state == "cancelled":
        warning = True
        text = "Проверка конкурентных цен остановлена пользователем. Последние подтверждённые цены сохранены."
    elif state in ("partial", "failed"):
        warning = True
        kind = "неполная" if state == "partial" else "ошибка"
        text = f"ВНИМАНИЕ: конкурентная проверка Chrome завершилась не полностью ({kind}) — сравнение цен неполное."
    else:
        warning = True
        text = "ВНИМАНИЕ: состояние связанного конкурентного задания Chrome неизвестно."
    return PriceFreshnessSummary(
        int(row["id"]), str(row["reason"]), job_id, state, own_at, competitor_at,
        finished_at, difference, warning, text,
    )


def cycle_summary(db, cycle_id: int) -> PriceFreshnessSummary | None:
    with db.read() as con:
        row = con.execute("SELECT * FROM price_sync_cycles WHERE id=?", (int(cycle_id),)).fetchone()
        if row is None:
            return None
        job = con.execute("SELECT state,updated FROM browser_price_jobs WHERE id=?", (row["job_id"],)).fetchone() if row["job_id"] else None
    return _build(row, job)


def latest_summary(db, client_id: str | None) -> PriceFreshnessSummary | None:
    if not client_id:
        return None
    with db.read() as con:
        row = con.execute(
            "SELECT * FROM price_sync_cycles WHERE client_id=? ORDER BY id DESC LIMIT 1", (str(client_id),),
        ).fetchone()
        if row is None:
            return None
        job = con.execute("SELECT state,updated FROM browser_price_jobs WHERE id=?", (row["job_id"],)).fetchone() if row["job_id"] else None
    return _build(row, job)

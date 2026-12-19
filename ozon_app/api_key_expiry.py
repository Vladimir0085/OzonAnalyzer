"""Срок действия API-ключа Ozon и однократное дневное напоминание за 7 дней."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json

from .windows_notifications import notify_windows


KEY_EXPIRY_SETTING = "api_key_expiry_v1"
KEY_LIFETIME_DAYS = 90
REMIND_BEFORE_DAYS = 7


@dataclass(frozen=True)
class KeyExpiryStatus:
    issued_on: date
    expires_on: date
    days_left: int

    @property
    def expired(self) -> bool:
        return self.days_left < 0


def parse_issue_date(value, *, today: date | None = None) -> date:
    """Понятная дата выпуска: ГГГГ-ММ-ДД или ДД.ММ.ГГГГ."""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            raise ValueError("Укажите дату выпуска API-ключа в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД.")
        parsed = None
        for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, pattern).date()
                break
            except ValueError:
                continue
        if parsed is None:
            raise ValueError("Укажите дату выпуска API-ключа в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД.")
    if today is not None and parsed > today:
        raise ValueError("Дата выпуска API-ключа не может быть в будущем.")
    return parsed


def expiry_status(issued_on, *, today: date | None = None) -> KeyExpiryStatus:
    issued = parse_issue_date(issued_on)
    expires = issued + timedelta(days=KEY_LIFETIME_DAYS)
    if today is None:
        today = date.today()
    return KeyExpiryStatus(issued, expires, (expires - today).days)


def load_key_info(db) -> dict | None:
    """Метаданные срока ключа без самого секрета; повреждённые данные игнорируются."""
    try:
        raw = db.get_setting(KEY_EXPIRY_SETTING, "")
        if not raw:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        client_id = str(data.get("client_id") or "").strip()
        issued = parse_issue_date(data.get("issued_on"))
        if not client_id:
            return None
        last = data.get("last_notified_on")
        if last:
            last = parse_issue_date(last).isoformat()
        else:
            last = None
        return {"client_id": client_id, "issued_on": issued.isoformat(), "last_notified_on": last}
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _store(db, info: dict) -> None:
    db.set_setting(KEY_EXPIRY_SETTING, json.dumps(info, ensure_ascii=False, separators=(",", ":")))


def save_key_info(db, client_id: str, issued_on, *, today: date | None = None) -> dict:
    """Запомнить дату выпуска нового/изменённого ключа и сбросить старые напоминания."""
    client_id = str(client_id or "").strip()
    if not client_id:
        raise ValueError("Сначала подключите кабинет Ozon Seller.")
    issued = parse_issue_date(issued_on, today=today)
    info = {"client_id": client_id, "issued_on": issued.isoformat(), "last_notified_on": None}
    _store(db, info)
    return info


def forget_key_info(db, client_id: str | None = None) -> None:
    """Удалить срок после отключения или смены кабинета."""
    info = load_key_info(db)
    if info is None:
        return
    if client_id is not None and info["client_id"] != str(client_id):
        return
    db.set_setting(KEY_EXPIRY_SETTING, "")


def expiry_message(status: KeyExpiryStatus) -> tuple[str, str]:
    until = status.expires_on.strftime("%d.%m.%Y")
    if status.days_left > 0:
        title = "Срок API-ключа Ozon истекает"
        body = (f"API-ключ Ozon Seller действует ещё {status.days_left} дн. — до {until}. "
                "Обновите ключ в личном кабинете Ozon и укажите новую дату выпуска в ОА.")
    elif status.days_left == 0:
        title = "Сегодня истекает срок API-ключа Ozon"
        body = (f"API-ключ Ozon Seller действует последний день — {until}. "
                "Обновите ключ в личном кабинете Ozon и укажите новую дату выпуска в ОА.")
    else:
        title = "Срок API-ключа Ozon истёк"
        body = (f"API-ключ Ozon Seller истёк {until} ({-status.days_left} дн. назад). "
                "Обновите ключ в личном кабинете Ozon и укажите новую дату выпуска в ОА.")
    return title, body


def remind_api_key_expiry(db, *, today: date | None = None, client_id: str | None = None,
                          notifier=None, now: date | None = None) -> KeyExpiryStatus | None:
    """Показать одно нативное напоминание в календарный день, начиная с 7 дней до срока.

    Вызывается фоновым/плановым работником. После успешной доставки записывает
    дату последнего уведомления, поэтому повторные тики и перезапуск не дублируют
    его в тот же день. Ошибка доставки не отмечается как показанная.
    """
    if today is None:
        today = now if now is not None else date.today()
    info = load_key_info(db)
    if info is None:
        return None
    if client_id is not None and info["client_id"] != str(client_id):
        return None
    try:
        status = expiry_status(info["issued_on"], today=today)
    except ValueError:
        return None
    if status.days_left > REMIND_BEFORE_DAYS:
        return None
    if info.get("last_notified_on") == today.isoformat():
        return None
    title, body = expiry_message(status)
    sender = notify_windows if notifier is None else notifier
    try:
        delivered = bool(sender(title, body))
    except Exception:
        delivered = False
    if not delivered:
        return None
    info["last_notified_on"] = today.isoformat()
    _store(db, info)
    return status

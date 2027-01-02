"""Local-clock scheduling and durable, account-scoped state. No network or GUI imports."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .config import storage_location_config_path

SCHEDULED = "По расписанию"
API_RETRY = "Повтор после ошибки"


class ScheduleBusy(Exception):
    pass


def schedule_home():
    override = os.environ.get("OZON_APP_DATA")
    return ((Path(override) / "timer") if override else
            storage_location_config_path().with_name("OZPriceAnalyzer.timer")).resolve()


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        temp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            for attempt in range(5):
                try:
                    os.replace(temp, path)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 4:
                        raise
                    time.sleep(.025 * (attempt+1))
        finally:
            f.close()
            temp.unlink(missing_ok=True)


@contextmanager
def lock(path):
    """OS releases the byte lock on process exit, including forced termination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ScheduleBusy from exc
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ScheduleBusy from exc
        yield


def parse_times(text):
    values = re.split(r"[,;\s]+", text.strip())
    if not values or any(not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", v, re.ASCII) for v in values):
        raise ValueError("Укажите местное время в формате ЧЧ:ММ, например 08:00, 14:00, 20:00.")
    checked = tuple(sorted({v.zfill(5) for v in values}))
    if len(checked) > 24:
        raise ValueError("Можно выбрать до 24 проверок в сутки.")
    return checked


@dataclass(frozen=True)
class Plan:
    enabled: bool = True
    background: bool = True
    startup: bool = True
    catch_up: bool = True
    mode: str = "interval"
    minutes: int = 180
    times: tuple = ("08:00", "14:00", "20:00")

    def __post_init__(self):
        if self.mode not in ("interval", "clock"):
            raise ValueError("Выберите интервал или время проверок.")
        if type(self.minutes) is not int or not 5 <= self.minutes <= 10080:
            raise ValueError("Интервал должен быть от 5 минут до 7 суток.")
        for flag in (self.enabled, self.background, self.startup, self.catch_up):
            if type(flag) is not bool:
                raise ValueError("Некорректные настройки расписания.")
        object.__setattr__(self, "times", parse_times(", ".join(self.times)))

    def next_after(self, stamp):
        if self.mode == "interval":
            return stamp + 60 * self.minutes
        date = datetime.fromtimestamp(stamp).date()
        for delta in (0, 1, 2):
            for clock in self.times:
                h, m = map(int, clock.split(":"))
                dt = datetime.combine(date + timedelta(days=delta), datetime.min.time()).replace(hour=h, minute=m)
                candidate = dt.timestamp()
                if candidate > stamp and datetime.fromtimestamp(candidate).strftime("%H:%M") == clock:
                    return candidate
        raise ValueError("Не удалось определить ближайшее местное время.")


def target(account, root):
    return [account, os.path.normcase(str(Path(root).resolve()))]


def bind(plan, account, root, executable, now=None):
    return dict(plan=asdict(plan), target=target(account, root), executable=executable,
                revision=os.urandom(12).hex(), saved=time.time() if now is None else now)


def state_path(home, profile):
    scope = hashlib.sha256(json.dumps(profile["target"], ensure_ascii=False).encode()).hexdigest()[:24]
    return home / ("state-" + scope + ".json")


@dataclass
class State:
    revision: str = ""
    session: str = ""
    next: float = 0
    retry: float = 0
    failures: int = 0
    started: float = 0
    finished: float = 0
    success: float = 0
    running: bool = False
    message: str = ""
    details: list = field(default_factory=list)

    @classmethod
    def read(cls, home, profile):
        return cls(**read_json(state_path(home, profile)))

    def save(self, home, profile):
        write_json(state_path(home, profile), asdict(self))

    def arm(self, profile, plan):
        if self.revision != profile["revision"]:
            self.revision = profile["revision"]
            self.next = plan.next_after(profile["saved"])
            self.retry = self.failures = 0

    def due(self, plan, now, session):
        # Called with the activity lock. A 'running' state without its owner means interruption.
        if self.running:
            self.running = False
            self.message = "Предыдущая проверка была прервана."
            self.retry = now
        login = self.session != session
        self.session = session
        if login and plan.startup:
            return "При входе в Windows"
        # A retry can be due at exactly the regular slot (see finish), or the
        # computer can wake after both deadlines. One full check covers both.
        if self.next and self.next <= now and (now - self.next <= 90 or plan.catch_up):
            return SCHEDULED
        if self.retry:
            if now < self.retry:
                return None
            if now - self.retry <= 90 or plan.catch_up:
                return API_RETRY
            self.retry = 0
        if now < self.next:
            return None
        if plan.mode == "clock":
            self.next = plan.next_after(now)
        else:
            seconds = plan.minutes * 60
            self.next += (int((now-self.next)//seconds)+1)*seconds
        return None

    def begin(self, reason, now, plan, session):
        self.started, self.running, self.message = now, True, reason
        self.session = session
        # Preserve the regular deadline while retrying the Seller API, even
        # across a process restart. A retry must not postpone the next slot.
        if reason != API_RETRY or not self.next or self.next <= now:
            self.next = plan.next_after(now)
        self.retry = 0

    def finish(self, result, now, plan):
        self.running, self.finished = False, now
        self.details = [s for s in (result.prices, *result.progress, *result.errors) if s][:30]
        if self.next <= now:
            self.next = plan.next_after(now)
        elif self.message == API_RETRY and plan.mode == "interval" and not result.errors and not result.cancelled:
            # Successful interval checks count from the latest refresh.
            self.next = plan.next_after(self.started)
        if result.cancelled:
            self.message = "Обновление остановлено."
            self.retry = self.failures = 0
        elif result.errors:
            self.message = "Обновлено не полностью: " + result.errors[0]
            self.failures = min(self.failures + 1, 5)
            self.retry = min(self.next, now + 60 * min(60, 5 * 2**(self.failures-1)))
        else:
            self.message = "Цены и заказы обновлены."
            self.success = now
            self.retry = self.failures = 0

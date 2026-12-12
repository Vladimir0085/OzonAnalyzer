"""Noninteractive demand worker. No Tk, financial download, marketplace price writes or passwords in arguments."""
from __future__ import annotations

import hashlib
import time
from dataclasses import asdict
from pathlib import Path

from .demand_schedule import Plan, ScheduleBusy, State, lock, read_json, target, write_json
from .windows_schedule import command_id, login_session


def _profile(home):
    return read_json(home / "schedule.json")


def _queue_browser_prices(service, reason):
    from .browser_prices import queue_job
    try:
        queue_job(service.db, reason, automatic=True)
    except (AttributeError, OSError, ValueError):
        pass
    except Exception:
        # A local browser task must never block the Seller API refresh.
        pass


def refresh_manual(home, service, credentials, today, notify, *, cancelled, prices_ready):
    from .seller_sync import OzonSyncResult, refresh_prices_and_orders
    with lock(home / "activity.lock"):
        profile = _profile(home)
        tracked = profile.get("target") == target(credentials.client_id, service.paths["root"])
        if tracked:
            plan = Plan(**profile["plan"])
            state = State.read(home, profile)
            state.arm(profile, plan)
            state.begin("Ручное обновление", time.time(), plan, login_session())
            state.save(home, profile)
        _queue_browser_prices(service, "Ручное обновление цен и заказов")
        try:
            result = refresh_prices_and_orders(service, credentials, today, notify, cancelled=cancelled,
                                              prices_ready=prices_ready)
        except Exception:
            result = OzonSyncResult(errors=["Не удалось обновить цены и заказы. Проверьте подключение и хранилище."])
        if tracked:
            state.finish(result, time.time(), plan)
            state.save(home, profile)
        return result


def tick(home, *, background, credentials=None, service=None, cancelled=lambda: False,
         clock=time.time, session=None, refresh=None):
    """Run at most one scheduled check. Return seconds until the next local check, or None to exit."""
    try:
        with lock(home / "activity.lock"):
            profile = _profile(home)
            if not profile:
                return None
            plan = Plan(**profile["plan"])
            if not plan.enabled or plan.background != background or profile["executable"] != command_id():
                return None
            if service is not None and (not credentials or
                    target(credentials.client_id, service.paths["root"]) != profile["target"]):
                return None
            identity = session or login_session()
            state = State.read(home, profile)
            old = asdict(state)
            state.arm(profile, plan)
            now = clock()
            reason = state.due(plan, now, identity)
            if reason is None:
                if old != asdict(state):
                    state.save(home, profile)
                return max(1, min(15, (state.retry or state.next)-now))
            state.begin(reason, now, plan, identity)
            state.save(home, profile)
            from .seller_sync import OzonSyncResult, refresh_prices_and_orders
            from .seller_reports import ozon_today
            from .seller_credentials import load_credentials
            from .service import AppService

            # Stops promptly after disabling, switching shops, or opening a newer build.
            last_read = 0.
            invalid = False
            def stopped():
                nonlocal last_read, invalid
                if invalid or cancelled():
                    return True
                at = time.monotonic()
                if at - last_read >= 1:
                    last_read = at
                    try:
                        invalid = _profile(home).get("revision") != profile["revision"]
                    except (ValueError, OSError):
                        invalid = True
                return invalid
            try:
                creds = credentials or load_credentials()
                root = Path(profile["target"][1])
                if not creds or creds.client_id != profile["target"][0]:
                    result = OzonSyncResult(errors=["Нет сохранённого ключа для выбранного кабинета."])
                elif not (root / "ozpriceanalyzer.sqlite3").is_file():
                    result = OzonSyncResult(errors=["Рабочее хранилище недоступно. Новая база не создавалась."])
                else:
                    working = service or AppService(root)
                    if reason != "Повтор после ошибки":
                        _queue_browser_prices(working, reason)
                    result = (refresh or refresh_prices_and_orders)(working, creds, ozon_today(),
                                                                   lambda _msg: None, cancelled=stopped)
            except Exception:
                result = OzonSyncResult(errors=["Не удалось закончить проверку. Проверьте подключение и хранилище."])
            state.finish(result, clock(), plan)
            state.save(home, profile)
            return max(1, min(15, (state.retry or state.next)-clock()))
    except ScheduleBusy:
        return 3


def worker_main(home):
    home = Path(home).resolve()
    # Do not create a database, open a window or contact Ozon for an unconfigured installation.
    if not (home / "schedule.json").is_file():
        return 0
    signature = hashlib.sha256(command_id().encode()).hexdigest()[:16]
    try:
        with lock(home / ("worker-" + signature + ".lock")):
            from .browser_bridge import Bridge
            bridge = Bridge(home, lambda: _profile(home)["target"][1])
            last_seen = 0.
            while True:
                now = time.time()
                if now - last_seen >= 60 or now < last_seen:
                    write_json(home / "worker.json", dict(at=now, executable=command_id()))
                    last_seen = now
                bridge.ensure()
                wait = tick(home, background=True)
                if wait is None:
                    return 0
                until = time.monotonic() + wait
                while time.monotonic() < until:
                    time.sleep(min(2, max(0, until - time.monotonic())))
                    active = _profile(home)
                    if (not active or active.get("executable") != command_id()
                            or not active["plan"]["enabled"] or not active["plan"]["background"]):
                        return 0
    except ScheduleBusy:
        return 0
    except (OSError, ValueError, TypeError, KeyError):
        return 1

"""Noninteractive demand worker. No Tk, financial download, marketplace price writes or passwords in arguments."""
from __future__ import annotations

import hashlib
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .demand_schedule import API_RETRY, SCHEDULED, Plan, ScheduleBusy, State, lock, read_json, target, write_json
from .windows_schedule import command_id, login_session


def _profile(home):
    return read_json(home / "schedule.json")


def _queue_browser_prices(service, reason, prices_at=None, *, cycle_id=None, now=None):
    from .browser_prices import queue_job
    from .competitor_checks import ozon_enabled
    try:
        if not ozon_enabled(service.db):
            return None
        return queue_job(service.db, reason, automatic=True, prices_at=prices_at, cycle_id=cycle_id, now=now)
    except (AttributeError, OSError, ValueError):
        pass
    except Exception:
        # A local browser task must never block the Seller API refresh.
        pass
    return None


def _start_price_cycle(service, client_id, reason, now):
    try:
        from .price_freshness import begin_cycle
        return begin_cycle(service.db, client_id, reason, None, now=now)
    except Exception:
        return None


def _finish_price_cycle(service, cycle_id, result, now, reason):
    if cycle_id is None:
        return
    try:
        from .price_freshness import finish_cycle, link_job
        # Строгая очерёдность: Chrome ставится только после успешного
        # получения и сохранения наших цен через Seller API.
        if getattr(result, "our_prices_at", None) is not None and not getattr(result, "cancelled", False):
            job_id = _queue_browser_prices(service, reason, result.our_prices_at, cycle_id=cycle_id, now=now)
            if job_id:
                try:
                    link_job(service.db, cycle_id, job_id)
                except Exception:
                    pass
        finish_cycle(
            service.db, cycle_id, own_prices_at=getattr(result, "our_prices_at", None),
            finished_at=now, cancelled=bool(getattr(result, "cancelled", False)), reason=reason,
        )
    except Exception:
        # Диагностика свежести не должна срывать обновление или менять его результат.
        pass


def _remind_api_key_expiry(profile, service, now):
    """Ежедневное напоминание о сроке ключа, не мешая обновлению цен и заказов."""
    try:
        root = Path(profile["target"][1])
        if not (root / "ozpriceanalyzer.sqlite3").is_file():
            return
        if service is None:
            from .service import AppService
            service = AppService(root)
        from .api_key_expiry import remind_api_key_expiry
        remind_api_key_expiry(
            service.db, today=datetime.fromtimestamp(now).date(),
            client_id=str(profile["target"][0]),
        )
    except Exception:
        # Уведомление о ключе никогда не должно срывать плановое обновление.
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
        cycle_id = _start_price_cycle(
            service, credentials.client_id, "Ручное обновление цен и заказов", time.time(),
        )
        try:
            result = refresh_prices_and_orders(service, credentials, today, notify, cancelled=cancelled,
                                              prices_ready=prices_ready)
        except Exception:
            result = OzonSyncResult(errors=["Не удалось обновить цены и заказы. Проверьте подключение и хранилище."])
        finished = time.time()
        _finish_price_cycle(service, cycle_id, result, finished, "Ручное обновление цен и заказов")
        if tracked:
            state.finish(result, finished, plan)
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
            _remind_api_key_expiry(profile, service, now)
            reason = state.due(plan, now, identity)
            if reason is None:
                if old != asdict(state):
                    state.save(home, profile)
                return max(1, min(15, (state.retry or state.next)-now))
            missed = state.next if state.next and state.next < now-90 else None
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
                cycle_id = None
                cycle_service = None
                creds = credentials or load_credentials()
                root = Path(profile["target"][1])
                if not creds or creds.client_id != profile["target"][0]:
                    result = OzonSyncResult(errors=["Нет сохранённого ключа для выбранного кабинета."])
                elif not (root / "ozpriceanalyzer.sqlite3").is_file():
                    result = OzonSyncResult(errors=["Рабочее хранилище недоступно. Новая база не создавалась."])
                else:
                    working = service or AppService(root)
                    cycle_service = working
                    if missed:
                        from .marketplace_journal import OZON_CHROME, record
                        from datetime import datetime as local_time
                        record(working.db, OZON_CHROME, "Расписание", "started",
                               "Пропущенный запуск " + local_time.fromtimestamp(missed).strftime("%d.%m %H:%M") +
                               " объединён с текущей проверкой.")
                    # Сначала наши цены через Seller API. Chrome-задание будет
                    # поставлено только после их успешного получения.
                    cycle_id = _start_price_cycle(working, creds.client_id, reason, now)
                    result = (refresh or refresh_prices_and_orders)(working, creds, ozon_today(),
                                                                   lambda _msg: None, cancelled=stopped)
            except Exception:
                result = OzonSyncResult(errors=["Не удалось закончить проверку. Проверьте подключение и хранилище."])
            finished = clock()
            if cycle_service is not None:
                if reason == API_RETRY and now < state.next <= finished and not result.cancelled:
                    # The API request spanned a scheduled check. Do not call the
                    # API again or turn this into a browser-only retry without WB.
                    from .marketplace_journal import OZON_CHROME, record
                    reason = SCHEDULED
                    record(cycle_service.db, OZON_CHROME, "Расписание", "started",
                           "Плановая проверка на " + datetime.fromtimestamp(state.next).strftime("%d.%m %H:%M")
                           + " объединена с текущим повтором Ozon Seller.", now=finished)
                _finish_price_cycle(cycle_service, cycle_id, result, finished, reason)
            state.finish(result, finished, plan)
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
                try:
                    from .browser_autostart import launch_pending_for_home
                    launch_pending_for_home(home)
                except Exception:
                    # Автозапуск Chrome не должен останавливать фоновый работник.
                    pass
                until = time.monotonic() + wait
                while time.monotonic() < until:
                    time.sleep(min(2, max(0, until - time.monotonic())))
                    active = _profile(home)
                    if (not active or active.get("executable") != command_id()
                            or not active["plan"]["enabled"] or not active["plan"]["background"]):
                        return 0
                    try:
                        from .wb_auto import auto_wb_after_ozon_for_home
                        auto_wb_after_ozon_for_home(home)
                    except Exception:
                        # Сбор WB не должен ронять Ozon-работник; его ошибки видны в настройках.
                        pass
    except ScheduleBusy:
        return 0
    except (OSError, ValueError, TypeError, KeyError):
        return 1

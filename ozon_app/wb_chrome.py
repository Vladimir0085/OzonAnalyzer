"""Read Wildberries prices from the user's ordinary Chrome window on Windows.

This uses Windows UI Automation, not the Ozon extension or a second browser
profile. It never changes the delivery city: a non-Moscow page is rejected.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
import time
from urllib.parse import urlsplit


class WbChromeError(RuntimeError):
    pass


class WbOutOfStock(WbChromeError):
    """The verified product page explicitly says it is out of stock."""


@dataclass(frozen=True)
class WbChromeQuote:
    nm_id: str
    name: str
    region: str
    wallet_kopecks: int
    no_wallet_kopecks: int
    checked_at: str


_MONEY = re.compile(r"\s*(\d[\d\s\u00a0\u202f]*)(?:[,.](\d{1,2}))?\s*₽\s*")


def _money(value: str) -> int | None:
    match = _MONEY.fullmatch(value)
    if not match:
        return None
    rubles = int(re.sub(r"\s", "", match.group(1)))
    kopecks = int((match.group(2) or "0").ljust(2, "0"))
    return rubles * 100 + kopecks


def parse_dialog(items: list[tuple[str, str]]) -> tuple[int, int]:
    """Return (WB Wallet, without Wallet) from the price details dialog."""
    names = [name.strip() for _kind, name in items]
    try:
        begin = names.index("Детализация цены")
        wallet_label = names.index("с WB Кошельком", begin + 1)
        ordinary_label = names.index("без WB Кошелька", wallet_label + 1)
    except ValueError as exc:
        raise WbChromeError("В карточке WB нет полной детализации двух цен.") from exc
    wallet_values = [_money(name) for name in names[begin + 1:wallet_label]]
    ordinary_values = [_money(name) for name in names[wallet_label + 1:ordinary_label]]
    wallet_values = [price for price in wallet_values if price is not None]
    ordinary_values = [price for price in ordinary_values if price is not None]
    if not wallet_values or not ordinary_values:
        raise WbChromeError("Не удалось прочитать цены WB с кошельком и без него.")
    wallet, ordinary = wallet_values[-1], ordinary_values[0]
    if wallet <= 0 or ordinary <= 0 or wallet > ordinary:
        raise WbChromeError("Цены WB в карточке противоречат условиям оплаты.")
    return wallet, ordinary


def _normal_url(value: str) -> str:
    return value if "://" in value else "https://" + value


def _current_nm(value: str) -> str | None:
    parsed = urlsplit(_normal_url(value))
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ("wildberries.ru", "www.wildberries.ru"):
        return None
    match = re.fullmatch(r"/catalog/(\d+)/detail\.aspx/?", parsed.path, re.IGNORECASE)
    return match.group(1) if match else None


def _chrome_window(process_id=None):
    from pywinauto import Desktop

    windows = [window for window in Desktop(backend="uia").windows()
               if window.window_text().endswith("Google Chrome")]
    if process_id is not None:
        wanted = int(process_id)
        windows = [window for window in windows
                   if int(getattr(window, "process_id", lambda: getattr(window.element_info, "process_id", -1))()) == wanted]
    if len(windows) != 1:
        raise WbChromeError(f"Нужно одно открытое окно Chrome; найдено: {len(windows)}.")
    return windows[0]


def wait_for_automation_chrome(process_id, *, cancelled, timeout=20):
    """Wait for the owned window and its tab strip before spending a card attempt."""
    if type(process_id) is not int or process_id <= 0:
        raise WbChromeError("Не удалось определить процесс служебного Chrome для WB.")
    deadline = time.monotonic() + timeout
    reason = "окно ещё не появилось"
    while time.monotonic() < deadline:
        if cancelled():
            raise InterruptedError("Остановлено пользователем.")
        try:
            window = _chrome_window(process_id)
            tabs = window.descendants(control_type="TabItem")
            buttons = [button for button in window.descendants(control_type="Button")
                       if button.window_text() == "Новая вкладка"]
            if tabs and len(buttons) == 1:
                return
            reason = "панель вкладок ещё не готова"
        except WbChromeError as exc:
            reason = str(exc)
        except InterruptedError:
            raise
        except Exception as exc:
            # The Windows accessibility provider can also raise COMError while
            # the browser is starting. Report the type if the wait expires.
            reason = f"окно временно недоступно ({type(exc).__name__})"
        time.sleep(0.25)
    raise WbChromeError(f"Служебный Chrome для WB не готов за {timeout} с. Причина — {reason}")


def _controls(window):
    return window.descendants()


def _address(controls) -> str:
    fields = [control for control in controls
              if control.element_info.control_type == "Edit"
              and control.element_info.automation_id == "view_1012"]
    if len(fields) != 1:
        raise WbChromeError("Не найдена адресная строка Chrome.")
    return fields[0].get_value()


def _page_info(controls, expected_nm: str) -> tuple[str, str]:
    actual = _current_nm(_address(controls))
    if actual != expected_nm:
        raise WbChromeError(f"Открыта другая карточка WB: {actual or 'неизвестно'}.")
    locations = [control.window_text().strip() for control in controls
                 if control.element_info.automation_id == "header-geo-address"]
    if locations != ["Москва"]:
        raise WbChromeError("Для проверки WB выберите город Москва в Chrome.")
    titles = [control.window_text().strip() for control in controls
              if control.element_info.control_type == "Document"
              and control.element_info.automation_id == "RootWebArea"
              and expected_nm in control.window_text()]
    if len(titles) != 1:
        raise WbChromeError("Карточка WB ещё не загрузилась или её артикул не совпадает.")
    name = titles[0].split(f" {expected_nm} ", 1)[0].strip()
    return name, locations[0]


def read_open_card(nm_id: str, *, timeout: float = 20, process_id=None, cancelled=lambda: False) -> WbChromeQuote:
    """Read one already opened WB card; leaves its tab open."""
    nm_id = str(nm_id).strip()
    window = _chrome_window(process_id)
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if cancelled():
            raise InterruptedError
        controls = _controls(window)
        try:
            name, region = _page_info(controls, nm_id)
            buttons = [control for control in controls
                       if control.element_info.control_type == "Button"
                       and _money(control.window_text()) is not None]
            labels = [" ".join((getattr(control.element_info, "name", "") or control.window_text()).split()).casefold()
                      for control in controls]
            unavailable = [index for index, label in enumerate(labels) if label == "нет в наличии"]
            # WB replaces the purchase block with a stock-out heading and a favourites
            # button. Other parts of the page can still expose numeric buttons.
            if any(not buttons or {"добавить в избранное", "в избранное"}.intersection(labels[index+1:index+6])
                   for index in unavailable):
                raise WbOutOfStock(f"Нет в наличии ({region}).")
            if len(buttons) != 1:
                raise WbChromeError("Не найдена единственная кнопка цены WB.")
            buttons[0].invoke()
            break
        except WbOutOfStock:
            raise
        except WbChromeError as exc:
            last_error = exc
            time.sleep(0.25)
    else:
        raise WbChromeError(str(last_error or "Карточка WB не загрузилась."))

    try:
        while time.monotonic() < deadline:
            if cancelled():
                raise InterruptedError
            controls = _controls(window)
            named = [(control.element_info.control_type, control.window_text())
                     for control in controls if control.window_text()]
            if any(value == "Детализация цены" for _kind, value in named):
                wallet, ordinary = parse_dialog(named)
                return WbChromeQuote(nm_id, name, region, wallet, ordinary,
                                     datetime.now().astimezone().isoformat(timespec="seconds"))
            time.sleep(0.25)
        raise WbChromeError("Окно детализации цены WB не открылось.")
    finally:
        controls = _controls(window)
        if any(control.window_text() == "Детализация цены" for control in controls):
            close_buttons = [control for control in controls
                             if control.element_info.control_type == "Button"
                             and control.window_text() == "Close"]
            if len(close_buttons) == 1:
                close_buttons[0].invoke()


def _tab_key(tab):
    identity = tab.element_info.runtime_id
    return tuple(identity) if isinstance(identity, (list, tuple)) else (identity,)


def _close_temporary_tab(window, owned_key) -> bool:
    """Close only the tab created by this check, even if the user switched tabs."""
    if owned_key is None:
        return False
    tabs = [tab for tab in window.descendants(control_type="TabItem")
            if _tab_key(tab) == owned_key]
    if len(tabs) != 1:
        return False
    close_buttons = [button for button in tabs[0].descendants(control_type="Button")
                     if button.window_text() == "Закрыть"]
    if len(close_buttons) != 1:
        return False
    close_buttons[0].invoke()
    return True


def collect_card(nm_id: str, url: str, *, timeout: float = 30, process_id=None, cancelled=lambda: False) -> WbChromeQuote:
    """Open a WB card in a temporary tab of ordinary Chrome and read both prices."""
    nm_id = str(nm_id).strip()
    if _current_nm(url) != nm_id:
        raise WbChromeError("Ссылка WB не соответствует номеру карточки.")
    window = _chrome_window(process_id)
    previous_keys = {_tab_key(tab) for tab in window.descendants(control_type="TabItem")}
    previous_tabs = len(previous_keys)
    new_tab_buttons = [control for control in window.descendants(control_type="Button")
                       if control.window_text() == "Новая вкладка"]
    if len(new_tab_buttons) != 1:
        raise WbChromeError("Не найдена кнопка новой вкладки Chrome.")
    if cancelled():
        raise InterruptedError
    new_tab_buttons[0].invoke()
    opened = False
    owned_key = None
    try:
        # Immediately after a cold Chrome start Ctrl+T may create the tab and
        # switch its title before UIA exposes the additional TabItem.  The old
        # 2-second window was too short and produced "11 → 11" on healthy tabs.
        for _ in range(40):
            if cancelled():
                raise InterruptedError
            tabs = window.descendants(control_type="TabItem")
            current_tabs = len(tabs)
            opened = (current_tabs == previous_tabs + 1
                      and window.window_text().startswith("Новая вкладка"))
            if opened:
                new_keys = {_tab_key(tab) for tab in tabs} - previous_keys
                if len(new_keys) == 1:
                    owned_key = new_keys.pop()
                break
            time.sleep(0.25)
        if not opened:
            raise WbChromeError(
                f"Chrome не подтвердил новую вкладку: {previous_tabs} → {current_tabs}; "
                f"заголовок: {window.window_text()}"
            )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            fields = [control for control in _controls(window)
                      if control.element_info.control_type == "Edit"
                      and control.element_info.automation_id == "view_1012"]
            if len(fields) == 1:
                break
            time.sleep(0.2)
        else:
            raise WbChromeError("После открытия вкладки не найдена адресная строка Chrome.")
        if cancelled():
            raise InterruptedError
        fields[0].set_edit_text(_normal_url(url))
        fields[0].type_keys("{ENTER}")
        return read_open_card(nm_id, timeout=timeout, process_id=process_id, cancelled=cancelled)
    finally:
        if opened and not cancelled():
            try:
                closed = _close_temporary_tab(window, owned_key)
                if closed:
                    # Закрытие вкладки Chrome асинхронное. Без ожидания следующий
                    # collect_card видел ещё старую вкладку и счётчик рос (69→69).
                    for _ in range(100):
                        time.sleep(0.1)
                        try:
                            if not any(_tab_key(tab) == owned_key
                                       for tab in _chrome_window(process_id).descendants(control_type="TabItem")):
                                break
                        except Exception:
                            break
            except Exception:
                # Losing the tab handle must not discard a successfully read price.
                pass

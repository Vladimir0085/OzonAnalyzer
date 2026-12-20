"""Открытие ссылок карточек Ozon в Google Chrome без смены браузера Windows."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


class ChromeLinkError(RuntimeError):
    """Понятная ошибка для пользователя: Chrome не найден или не запустился."""


def chrome_candidates(env=None):
    """Известные пути установки Chrome для текущего пользователя Windows."""
    source = os.environ if env is None else env
    seen = set()
    for variable in ("PROGRAMFILES", "PROGRAMW6432", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = source.get(variable)
        if not base:
            continue
        candidate = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
        key = str(candidate).casefold()
        if key not in seen:
            seen.add(key)
            yield candidate


def find_chrome(env=None, *, which=None):
    """Вернуть существующий chrome.exe из стандартных мест или PATH, не запуская его."""
    for candidate in chrome_candidates(env):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    lookup = shutil.which if which is None else which
    for name in ("chrome.exe", "chrome", "google-chrome", "google-chrome-stable"):
        try:
            found = lookup(name)
        except OSError:
            found = None
        if found:
            try:
                path = Path(found)
                if path.is_file():
                    return path
            except OSError:
                continue
    return None


def _card_url(url):
    value = str(url or "").strip()
    if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ChromeLinkError("Некорректная ссылка на карточку Ozon.")
    try:
        parts = urlsplit(value)
    except ValueError:
        raise ChromeLinkError("Некорректная ссылка на карточку Ozon.") from None
    if (parts.scheme != "https" or parts.hostname not in ("ozon.ru", "www.ozon.ru")
            or parts.username is not None or parts.password is not None
            or not parts.path.startswith("/product/")):
        raise ChromeLinkError("Открывать через Chrome можно только полные HTTPS-ссылки карточек Ozon.")
    return value


def open_in_chrome(url, *, env=None, which=None, popen=None):
    """Открыть ссылку именно в Chrome; системный браузер по умолчанию не используется.

    Если Chrome уже запущен, его процесс откроет новую вкладку; если закрыт —
    будет запущен новый Chrome с этой ссылкой. Возвращает объект процесса
    запуска (или результат подменённой функции в тестах), не ожидая закрытия
    браузера и не меняя реестр ассоциаций Windows.
    """
    return _launch_validated_in_chrome(_card_url(url), env=env, which=which, popen=popen)


def open_wb_card_in_chrome(url, *, env=None, which=None, popen=None):
    """Открыть в Chrome проверенную полную ссылку карточки Wildberries."""
    from .wb_prices import card_url
    try:
        _nm, target = card_url(url)
    except ValueError:
        raise ChromeLinkError(
            "Открывать через Chrome можно только полные HTTPS-ссылки карточек Wildberries."
        ) from None
    return _launch_validated_in_chrome(target, env=env, which=which, popen=popen)


def _launch_validated_in_chrome(target, *, env=None, which=None, popen=None):
    """Запустить Chrome только с уже проверенным canonical URL карточки."""
    executable = find_chrome(env=env, which=which)
    if executable is None:
        raise ChromeLinkError(
            "Google Chrome не найден. Установите Chrome или укажите его в системе; "
            "браузер Windows по умолчанию не изменялся."
        )
    runner = subprocess.Popen if popen is None else popen
    try:
        return runner(
            [str(executable), target],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except (OSError, ValueError) as exc:
        raise ChromeLinkError(
            "Не удалось запустить Google Chrome для открытия ссылки. "
            "Браузер Windows по умолчанию не изменялся."
        ) from exc


def _hidden_process(command, *, timeout=8):
    """Запустить системную команду без окна консоли."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, creationflags=flags, check=False,
    )


def chrome_process_ids() -> set[int] | None:
    """PID chrome.exe по tasklist. None — проверить не удалось (fail-safe)."""
    if os.name != "nt":
        return None
    try:
        result = _hidden_process(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/FO", "CSV", "/NH"],
            timeout=6,
        )
        if result.returncode != 0:
            return None
        answer = set()
        for raw in result.stdout.decode("mbcs", errors="replace").splitlines():
            cells = [cell.strip().strip('"') for cell in raw.split('","')]
            if len(cells) >= 2 and cells[0].strip('"').casefold() == "chrome.exe":
                try:
                    answer.add(int(cells[1].strip('"')))
                except ValueError:
                    continue
        return answer
    except (OSError, subprocess.SubprocessError):
        return None


def close_chrome_tree(pid: int) -> tuple[bool, str]:
    """Закрыть только подтверждённый chrome.exe и его дочерние процессы."""
    try:
        pid = int(pid)
        if pid <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return False, "Некорректный PID Chrome."
    running = chrome_process_ids()
    if running is None:
        return False, "Не удалось проверить процессы Chrome."
    if pid not in running:
        return True, "Процесс Chrome уже завершён."
    try:
        result = _hidden_process(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=12)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Не удалось закрыть Chrome: {type(exc).__name__}."
    if result.returncode != 0:
        detail = result.stderr.decode("mbcs", errors="replace").strip().replace("\r", " ").replace("\n", " ")
        return False, f"taskkill не закрыл Chrome: {detail[:220] or 'код ' + str(result.returncode)}"
    return True, "Chrome закрыт после завершения задания."

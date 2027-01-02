"""Windows-only identification and graceful close of OA-owned Chrome."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path


def _run(command, timeout=8):
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=False,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def chrome_process_ids():
    """Return live chrome.exe PIDs, or None when detection is unavailable."""
    if os.name != "nt":
        return None
    try:
        result = _run(["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/FO", "CSV", "/NH"], 6)
        if result.returncode != 0:
            return None
        result_ids = set()
        for raw in result.stdout.decode("mbcs", errors="replace").splitlines():
            cells = [cell.strip().strip('"') for cell in raw.split('","')]
            if len(cells) >= 2 and cells[0].casefold() == "chrome.exe":
                try:
                    result_ids.add(int(cells[1]))
                except ValueError:
                    pass
        return result_ids
    except (OSError, subprocess.SubprocessError):
        return None


def automation_profile_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "OZPriceAnalyzer" / "chrome-automation"


def launch_automation_chrome(url="about:blank", *, popen=None):
    """Start a separate clean Chrome window; never attach to the user's Chrome."""
    from .chrome_links import find_chrome, ChromeLinkError
    executable = find_chrome()
    if executable is None:
        raise ChromeLinkError("Google Chrome не найден.")
    profile = automation_profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    runner = subprocess.Popen if popen is None else popen
    try:
        # Расширение Ozon уже установлено и привязано в этом профиле
        # (через chrome://extensions). Командные флаги --load-extension
        # Chrome153 игнорирует, поэтому профиль открывается обычным способом.
        command = [str(executable), f"--user-data-dir={profile}", "--no-first-run",
                   "--no-default-browser-check", "--new-window", str(url)]
        return runner(
            command,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except (OSError, ValueError) as exc:
        raise ChromeLinkError("Не удалось запустить отдельный Chrome для ОА.") from exc


def _chrome_command(pid):
    # Destroy all WMI proxies before the caller leaves its COM apartment.
    import win32com.client
    wmi = win32com.client.GetObject("winmgmts:root/cimv2")
    rows = wmi.ExecQuery(f"SELECT CommandLine FROM Win32_Process WHERE ProcessId={int(pid)} AND Name='chrome.exe'")
    return next((str(row.CommandLine or "") for row in rows), "")


def is_automation_browser(pid):
    """Check the dedicated profile again before closing, even if Windows recycled a PID."""
    if os.name != "nt" or not pid or int(pid) <= 0:
        return False
    try:
        import pythoncom
        pythoncom.CoInitialize()
        try:
            cmd = _chrome_command(pid)
        finally:
            pythoncom.CoUninitialize()
        match = re.search(r'(?:^|\s)"?--user-data-dir=(?:"([^"]+)"|([^"]+)"(?:\s|$)|([^\s"]+))', cmd, re.I)
        if match and " --type=" not in cmd:
            profile = next(value for value in match.groups() if value)
            return os.path.normcase(os.path.normpath(profile)) == os.path.normcase(str(automation_profile_dir()))
    except Exception:
        return False
    return False


def _close_browser_window(pid):
    """Close one dedicated browser window, not the process tree or utility windows."""
    import win32api
    import win32con
    import win32event
    import win32gui
    import win32process

    # Hold a handle to the identified process while validating ownership and
    # waiting for exit. A successful PostMessage by itself proves no shutdown.
    process = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
    try:
        if not is_automation_browser(pid):
            return False, "Не удалось подтвердить служебный профиль ОА. Chrome оставлен открытым."
        windows = []

        def collect(hwnd, _):
            if (win32gui.IsWindowVisible(hwnd) and
                    win32process.GetWindowThreadProcessId(hwnd)[1] == pid and
                    win32gui.GetClassName(hwnd) == "Chrome_WidgetWin_1" and
                    not win32gui.GetWindow(hwnd, win32con.GW_OWNER)):
                windows.append(hwnd)
            return True

        win32gui.EnumWindows(collect, None)
        if len(windows) > 1:
            return False, "В служебном профиле несколько окон. Они оставлены открытыми."
        if windows:
            hwnd = windows[0]
            if (win32event.WaitForSingleObject(process, 0) == win32event.WAIT_TIMEOUT and
                    win32process.GetWindowThreadProcessId(hwnd)[1] == pid):
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        if win32event.WaitForSingleObject(process, 12000) == win32event.WAIT_OBJECT_0:
            return True, "Служебный Chrome закрыт штатно. Завершение процесса подтверждено."
        return False, "Не удалось подтвердить выход служебного Chrome за 12 с. Проверьте окно браузера."
    finally:
        process.Close()


def request_graceful_close(pid):
    """Only report a closed browser after its process has exited."""
    try:
        pid = int(pid)
        if pid <= 0:
            return False, "Некорректный PID Chrome."
        ids = chrome_process_ids()
        if ids is None:
            return False, "Не удалось проверить процессы Chrome."
        if pid not in ids:
            return True, "Chrome уже завершён."
        if not is_automation_browser(pid):
            return False, "Принадлежность окна ОА не подтверждена. Chrome оставлен открытым."
        return _close_browser_window(pid)
    except Exception as exc:
        # The window may have disappeared while it was being enumerated.
        ids = chrome_process_ids()
        if ids is not None and isinstance(pid, int) and pid > 0 and pid not in ids:
            return True, "Chrome уже завершён."
        return False, f"Не удалось штатно закрыть Chrome ({type(exc).__name__})."

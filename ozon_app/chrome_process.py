"""Windows-only identification and graceful close of OA-owned Chrome."""
from __future__ import annotations

import os
import subprocess
import time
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


def is_automation_browser(pid):
    """Check the dedicated profile again before closing, even if Windows recycled a PID."""
    if os.name != "nt" or not pid or int(pid) <= 0:
        return False
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            wmi = win32com.client.GetObject("winmgmts:root/cimv2")
            rows = wmi.ExecQuery(f"SELECT CommandLine FROM Win32_Process WHERE ProcessId={int(pid)} AND Name='chrome.exe'")
            for row in rows:
                import re
                cmd = str(row.CommandLine or "")
                match = re.search(r'(?:^|\s)"?--user-data-dir=(?:"([^"]+)"|([^"]+)"(?:\s|$)|([^\s"]+))', cmd, re.I)
                if match and " --type=" not in cmd:
                    profile = next(value for value in match.groups() if value)
                    return os.path.normcase(os.path.normpath(profile)) == os.path.normcase(str(automation_profile_dir()))
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        return False
    return False


def request_graceful_close(pid):
    """Ask Chrome to close normally (no /F); never force-terminate user tabs."""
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
        # No /F: Chrome receives a normal close request and can save its session.
        result = _run(["taskkill", "/PID", str(pid)], 12)
        if result.returncode != 0:
            text = result.stderr.decode("mbcs", errors="replace").strip().replace("\r", " ").replace("\n", " ")
            return False, ("Не удалось мягко закрыть Chrome: " + text)[:280]
        return True, "Chrome закрыт штатно после завершения сбора цен."
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        return False, f"Не удалось мягко закрыть Chrome: {type(exc).__name__}."


def restart_after_ozon(pid):
    """Finish the OA-owned automation Chrome after Ozon before starting WB.

    The extension may close its tab while Chrome's UIA provider is already
    stale. This helper is only for the PID recorded from launch_automation_chrome,
    never for the user's default Chrome profile.
    """
    ids = chrome_process_ids()
    if ids is None:
        return "Не удалось проверить процессы Chrome."
    pid = int(pid or 0)
    if pid <= 0 or pid not in ids:
        return "Ozon Chrome уже завершён."
    ok, detail = request_graceful_close(pid)
    for _ in range(20):
        time.sleep(0.25)
        if pid not in (chrome_process_ids() or set()):
            return detail
    if not is_automation_browser(pid):
        return "Профиль Chrome не подтверждён. Личное окно оставлено открытым."
    try:
        result = _run(["taskkill", "/PID", str(pid), "/T", "/F"], 12)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Не удалось завершить специализированный Chrome ОА: {type(exc).__name__}."
    for _ in range(20):
        time.sleep(0.25)
        if pid not in (chrome_process_ids() or set()):
            return "Специализированный Chrome ОА завершён после Ozon перед новым запуском WB."
    return "Специализированный Chrome ОА не завершился."

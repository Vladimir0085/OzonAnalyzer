"""A visible Task Scheduler entry for the signed-in user, running the same Windows build."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET


def command():
    runner = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False):
        return str(runner), []
    windowed = runner.with_name("pythonw.exe")
    return str(windowed if sys.platform == "win32" and windowed.exists() else runner), [
        str(Path(__file__).resolve().parents[1] / "main.py")]


def command_id():
    return os.path.normcase(subprocess.list2cmdline([command()[0], *command()[1]]))


def _system(name, args):
    path = Path(os.environ["SystemRoot"]) / "System32" / (name + ".exe")
    return subprocess.run([str(path), *args], capture_output=True, timeout=20,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)


@lru_cache(maxsize=1)
def user_sid():
    r = _system("whoami", ["/user", "/fo", "csv", "/nh"])
    sid = re.search(rb"\bS-1-[\d-]+", r.stdout, re.I)
    if r.returncode or not sid:
        raise OSError("Не удалось определить пользователя Windows.")
    return sid[0].decode("ascii").upper()


@lru_cache(maxsize=1)
def login_session():
    if sys.platform == "win32":
        try:
            r = _system("whoami", ["/logonid"])
            sid = re.search(rb"\bS-1-[\d-]+", r.stdout, re.I)
            if r.returncode == 0 and sid:
                return sid[0].decode("ascii").upper()
        except (OSError, subprocess.SubprocessError):
            pass
        import ctypes
        import time
        uptime = ctypes.windll.kernel32.GetTickCount64
        uptime.restype = ctypes.c_uint64
        return "boot-" + str(round((time.time() - uptime()/1000)/60))
    return "session-" + os.environ.get("XDG_SESSION_ID", str(os.getsid(0)))


def task_name(home):
    suffix = hashlib.sha256(os.path.normcase(str(home.resolve())).encode()).hexdigest()[:10]
    return "OZPriceAnalyzer - Prices and orders - " + suffix + " - " + user_sid()


def task_xml(sid, executable, args, home, now):
    root = ET.Element("Task", version="1.2", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task")
    def add(parent, name, text=None, **attrs):
        child = ET.SubElement(parent, name, attrs)
        child.text = text
        return child
    info = add(root, "RegistrationInfo")
    add(info, "Description", "ОА: обновление цен и заказов Ozon. Расписание и отключение — в настройках ОА.")
    triggers = add(root, "Triggers")
    logon = add(triggers, "LogonTrigger")
    add(logon, "UserId", sid)
    # Recover a stopped background process. While it is running, IgnoreNew skips this trigger.
    guard = add(triggers, "TimeTrigger")
    add(guard, "StartBoundary", (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S"))
    repeat = add(guard, "Repetition")
    add(repeat, "Interval", "PT15M")
    principals = add(root, "Principals")
    user = add(principals, "Principal", id="Owner")
    add(user, "UserId", sid)
    add(user, "LogonType", "InteractiveToken")
    add(user, "RunLevel", "LeastPrivilege")
    settings = add(root, "Settings")
    for key, value in (("MultipleInstancesPolicy","IgnoreNew"), ("DisallowStartIfOnBatteries","false"),
                       ("StopIfGoingOnBatteries","false"), ("StartWhenAvailable","true"),
                       ("ExecutionTimeLimit","PT0S")):
        add(settings, key, value)
    action = add(add(root, "Actions", Context="Owner"), "Exec")
    add(action, "Command", executable)
    add(action, "Arguments", subprocess.list2cmdline([*args, "--ozon-schedule-worker", str(home)]))
    add(action, "WorkingDirectory", str(Path(executable).parent))
    return ET.tostring(root, encoding="utf-16", xml_declaration=True)


def _task(args):
    r = _system("schtasks", args)
    if r.returncode:
        # Preserve readable OS diagnostics but never include request bodies or credentials.
        message = (r.stderr or r.stdout).decode("oem", errors="replace").strip()
        raise OSError(message[:360] or "Планировщик Windows не выполнил команду.")


def _matching_task(xml, exe, args, home):
    try:
        tree = ET.fromstring(xml)
    except (ValueError, ET.ParseError):
        # schtasks can redirect OEM bytes while retaining an XML UTF-16 declaration.
        for encoding in ("utf-8-sig", "oem", "utf-16"):
            try:
                content = xml.decode(encoding).lstrip("\ufeff")
                tree = ET.fromstring(content.split("?>", 1)[-1])
                break
            except (UnicodeError, LookupError, ValueError, ET.ParseError):
                continue
        else:
            return False
    get = lambda part: tree.findtext(".//{*}" + part)
    return (get("Command") == exe
            and get("Arguments") == subprocess.list2cmdline([*args, "--ozon-schedule-worker", str(home)])
            and get("LogonType") == "InteractiveToken"
            and tree.find(".//{*}LogonTrigger/{*}UserId") is not None
            and get("MultipleInstancesPolicy") == "IgnoreNew"
            and tree.findtext(".//{*}Settings/{*}Enabled", "true") != "false")


# schtasks /Query can replace characters outside the console code page and omit
# default XML settings. Read the registered definition via Task Scheduler COM.
_INSPECT = r"""
$ErrorActionPreference = 'Stop'
try {
    $service = New-Object -ComObject 'Schedule.Service'
    $service.Connect()
    $task = $service.GetFolder('\').GetTask($env:OZPRICE_SCHEDULE_QUERY)
    $definition = $task.Definition
    $action = $definition.Actions.Item(1)
    $logon = $false
    $recovery = $false
    for ($i = 1; $i -le $definition.Triggers.Count; $i++) {
        $trigger = $definition.Triggers.Item($i)
        if ($trigger.Enabled) {
            if ([int]$trigger.Type -eq 9 -and $trigger.UserId) { $logon = $true }
            if ([int]$trigger.Type -eq 1 -and $trigger.Repetition.Interval -eq 'PT15M') {
                $recovery = $true
            }
        }
    }
    $fields = [ordered]@{
        command = [string]$action.Path
        arguments = [string]$action.Arguments
        kind = [int]$action.Type
        count = [int]$definition.Actions.Count
        login = [int]$definition.Principal.LogonType
        level = [int]$definition.Principal.RunLevel
        instances = [int]$definition.Settings.MultipleInstances
        enabled = [bool]$task.Enabled
        logon = $logon
        recovery = $recovery
    }
    $bytes = [Text.Encoding]::UTF8.GetBytes(($fields | ConvertTo-Json -Compress))
    $out = [Console]::OpenStandardOutput()
    $out.Write($bytes, 0, $bytes.Length)
    $out.Flush()
} catch { exit 3 }
"""


def inspect_task(name):
    powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    try:
        r = subprocess.run([str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _INSPECT],
                           env=dict(os.environ, OZPRICE_SCHEDULE_QUERY=name), capture_output=True,
                           timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
        return json.loads(r.stdout.decode("utf-8")) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def matches_registered(info, exe, args, home):
    if not isinstance(info, dict):
        return False
    return (os.path.normcase(os.path.normpath(info.get("command", "").strip('"'))) ==
            os.path.normcase(os.path.normpath(exe))
            and info.get("arguments", "").strip() ==
            subprocess.list2cmdline([*args, "--ozon-schedule-worker", str(home)])
            and info.get("kind") == 0 and info.get("count") == 1
            and info.get("login") == 3 and info.get("level") == 0
            and info.get("instances") == 2 and info.get("enabled") is True
            and info.get("logon") is True and info.get("recovery") is True)


def install(home, *, start=True):
    exe, args = command()
    name = task_name(home)
    previous = _system("schtasks", ["/Query", "/TN", name, "/XML"])
    info = inspect_task(name) if not previous.returncode else None
    same = not previous.returncode and (matches_registered(info, exe, args, home)
                                      if info is not None else _matching_task(previous.stdout, exe, args, home))
    if not same:
        contents = task_xml(user_sid(), exe, args, home, datetime.now())
        home.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=home) as stage:
            xml = Path(stage) / "schedule.xml"
            xml.write_bytes(contents)
            _task(["/Create", "/TN", name, "/XML", str(xml), "/F"])
    if start:
        _task(["/Run", "/TN", name])
        if not same and not previous.returncode:
            # An old portable build can still be exiting; IgnoreNew would ignore /Run until then.
            # The worker lock ensures a single instance of the newly registered build.
            subprocess.Popen([exe, *args, "--ozon-schedule-worker", str(home)], cwd=str(Path(exe).parent),
                             env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"), close_fds=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def remove(home):
    import ctypes
    try:
        _task(["/Delete", "/TN", task_name(home), "/F"])
    except OSError as exc:
        # A manually deleted task is already disabled; retain permission/service errors.
        if ctypes.FormatError(2).strip().rstrip(".").casefold() not in str(exc).casefold():
            raise

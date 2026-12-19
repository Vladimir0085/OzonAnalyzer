"""Нативные уведомления Windows для OZ Price Analyzer без внешних пакетов."""
from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path


def _encoded(script: str) -> str:
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def _powershell(title: str, message: str, app_id: str = "OZPriceAnalyzer") -> str:
    """Скрипт WinRT Toast с запасным родным Windows Forms balloon."""
    def b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    return r"""
$ErrorActionPreference = 'Stop'
$title = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__TITLE__'))
$message = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__MESSAGE__'))
$appId = '__APP__'
try {
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml([Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02).GetXml())
    $nodes = $xml.GetElementsByTagName('text')
    $nodes.Item(0).AppendChild($xml.CreateTextNode($title)) | Out-Null
    $nodes.Item(1).AppendChild($xml.CreateTextNode($message)) | Out-Null
    $xml.DocumentElement.SetAttribute('duration', 'long')
    $toast = New-Object Windows.UI.Notifications.ToastNotification $xml
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    [Console]::Out.WriteLine('TOAST_OK')
} catch {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $notify = New-Object System.Windows.Forms.NotifyIcon
    $notify.Icon = [System.Drawing.SystemIcons]::Information
    $notify.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
    $notify.BalloonTipTitle = $title
    $notify.BalloonTipText = $message
    $notify.Visible = $true
    $notify.ShowBalloonTip(10000)
    Start-Sleep -Seconds 8
    $notify.Dispose()
    [Console]::Out.WriteLine('BALLOON_OK')
}
""".replace("__TITLE__", b64(title)).replace("__MESSAGE__", b64(message)).replace("__APP__", app_id)


def notify_windows(title: str, message: str, *, app_id: str = "OZPriceAnalyzer",
                   platform: str | None = None, runner=subprocess.run) -> bool:
    """Показать уведомление Windows. True — Windows приняла его; ошибок не бросает."""
    if platform is None:
        platform = sys.platform
    if platform != "win32" or not title or not message:
        return False
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    command = [
        str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden", "-EncodedCommand", _encoded(_powershell(title, message, app_id)),
    ]
    try:
        result = runner(
            command, capture_output=True, text=True, timeout=20, check=False,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return result.returncode == 0 and ("TOAST_OK" in result.stdout or "BALLOON_OK" in result.stdout)

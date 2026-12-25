"""Zero-dependency Windows Toast notification helper."""

from __future__ import annotations

import base64
import logging
import os
import re
import subprocess
from xml.sax.saxutils import escape as xml_escape


_PS_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
_ILLEGAL_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _sanitize_ps_here_string(text: str) -> str:
    """Strip illegal XML 1.0 control chars and prevent premature here-string termination (`'@`)."""
    cleaned = _ILLEGAL_XML_CTRL_RE.sub("", text)
    return cleaned.replace("\r\n", "\n").replace("\r", "\n").replace("\n'@", "\n' @")


def build_toast_ps_script(title: str, message: str) -> str:
    """Build a safe PowerShell script using a literal single-quoted here-string."""
    safe_title = _sanitize_ps_here_string(xml_escape(_ILLEGAL_XML_CTRL_RE.sub("", title.strip()[:120])))
    safe_message = _sanitize_ps_here_string(xml_escape(_ILLEGAL_XML_CTRL_RE.sub("", message.strip()[:400])))

    return f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = @'
<toast>
  <visual>
    <binding template="ToastGeneric">
      <text>{safe_title}</text>
      <text>{safe_message}</text>
    </binding>
  </visual>
</toast>
'@
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
$toast = New-Object Windows.UI.Notifications.ToastNotification $doc
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_PS_APP_ID}')
$notifier.Show($toast)
"""


def show_windows_toast(title: str, message: str, logger: logging.Logger | None = None) -> bool:
    """Display a Windows 10/11 Toast notification silently without third-party dependencies."""
    if os.name != "nt":
        return False

    ps_script = build_toast_ps_script(title, message)
    try:
        encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        kwargs: dict = {
            "capture_output": True,
            "timeout": 10,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        }
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-EncodedCommand",
                encoded,
            ],
            **kwargs,
        )
        return proc.returncode == 0
    except Exception as exc:
        if logger:
            logger.debug("Bildirim gösterilemedi: %s", exc)
        return False

"""Windows Task Scheduler integration for silent auto-backup after logon."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from .config import PROJECT_ROOT
from .i18n import t


DEFAULT_TASK_NAME = "SaveGuard_AutoBackup"
_TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


@dataclass
class TaskStatus:
    """Status snapshot of the Windows Scheduled Task."""

    installed: bool
    enabled: bool = False
    task_name: str = DEFAULT_TASK_NAME
    delay_minutes: int | None = None
    repeat_interval_hours: int = 0
    command: str = ""
    arguments: str = ""
    last_run_time: str | None = None
    next_run_time: str | None = None
    last_result: int | None = None
    error: str | None = None


def _subprocess_kwargs() -> dict:
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def resolve_pythonw_executable(project_root: Path | None = None) -> Path:
    """Prefer project venv pythonw.exe so background runs never flash a console window."""
    root = Path(project_root) if project_root else PROJECT_ROOT
    candidates = [
        root / ".venv" / "Scripts" / "pythonw.exe",
        Path(sys.executable).with_name("pythonw.exe"),
        root / ".venv" / "Scripts" / "python.exe",
        Path(sys.executable),
    ]
    for cand in candidates:
        if cand.exists():
            return cand.resolve()
    return Path(sys.executable).resolve()


def _current_windows_user_id() -> str:
    domain = os.environ.get("USERDOMAIN", "").strip()
    username = os.environ.get("USERNAME", "").strip()
    if domain and username:
        return f"{domain}\\{username}"
    return username


def build_task_xml(
    *,
    delay_minutes: int = 5,
    repeat_interval_hours: int = 2,
    start_boundary: datetime | None = None,
    python_exe: Path | None = None,
    script_path: Path | None = None,
    working_dir: Path | None = None,
    user_id: str | None = None,
    frozen_exe: Path | None = None,
) -> str:
    """Build a Windows Task Scheduler v1.2 XML definition (logon + delay, plus optional hourly TimeTrigger).

    Supports both standard Python execution (`pythonw.exe "app\\run_backup.py" --silent --notify`)
    and standalone PyInstaller executable mode (`SaveGuard.exe --backup --silent --notify`).
    """
    delay = max(1, int(delay_minutes))
    repeat_hours = max(0, int(repeat_interval_hours))
    is_frozen = frozen_exe is not None or (
        python_exe is None and script_path is None and getattr(sys, "frozen", False)
    )
    if is_frozen:
        exe_path = Path(frozen_exe) if frozen_exe else Path(sys.executable).resolve()
        root = Path(working_dir) if working_dir else exe_path.parent
        exec_cmd = str(exe_path)
        args = "--backup --silent --notify"
    else:
        root = Path(working_dir) if working_dir else PROJECT_ROOT
        py_exe = Path(python_exe) if python_exe else resolve_pythonw_executable(root)
        runner = Path(script_path) if script_path else (root / "app" / "run_backup.py")
        exec_cmd = str(py_exe)
        args = f'"{runner}" --silent --notify'

    uid = user_id if user_id is not None else _current_windows_user_id()
    user_block = f"<UserId>{xml_escape(uid)}</UserId>" if uid else ""
    time_trigger_block = ""
    if repeat_hours > 0:
        first_run = start_boundary or (datetime.now() + timedelta(hours=repeat_hours)).replace(microsecond=0)
        boundary_iso = first_run.strftime("%Y-%m-%dT%H:%M:%S")
        time_trigger_block = (
            f"\n    <TimeTrigger>\n"
            f"      <Repetition>\n"
            f"        <Interval>PT{repeat_hours}H</Interval>\n"
            f"        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
            f"      </Repetition>\n"
            f"      <StartBoundary>{boundary_iso}</StartBoundary>\n"
            f"      <Enabled>true</Enabled>\n"
            f"    </TimeTrigger>"
        )
    desc_repeat = f" and every {repeat_hours} hour(s)" if repeat_hours > 0 else ""

    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>SaveGuard - Automatically backs up game save files {delay} minute(s) after logon{desc_repeat}.</Description>
    <Author>{xml_escape(uid or "SaveGuard")}</Author>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      {user_block}
      <Delay>PT{delay}M</Delay>
    </LogonTrigger>{time_trigger_block}
  </Triggers>
  <Principals>
    <Principal id="Author">
      {user_block}
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{xml_escape(exec_cmd)}</Command>
      <Arguments>{xml_escape(args)}</Arguments>
      <WorkingDirectory>{xml_escape(str(root))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def parse_iso_delay_minutes(delay_str: str | None) -> int | None:
    """Parse an ISO-8601 duration like 'PT5M' or 'PT1H30M' into whole minutes."""
    if not delay_str:
        return None
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", delay_str.strip(), re.IGNORECASE)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 60 + minutes + (1 if seconds >= 30 else 0)


def install_task(
    delay_minutes: int = 5,
    *,
    repeat_interval_hours: int = 2,
    task_name: str = DEFAULT_TASK_NAME,
    project_root: Path | None = None,
) -> tuple[bool, str]:
    """Create or update the Windows Scheduled Task without needing Admin rights."""
    if os.name != "nt":
        return False, t("sched_windows_only")

    repeat_hours = max(0, int(repeat_interval_hours))
    xml_text = build_task_xml(
        delay_minutes=delay_minutes,
        repeat_interval_hours=repeat_hours,
        working_dir=project_root,
    )
    tmp_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".xml",
            encoding="utf-16",
            delete=False,
        ) as fh:
            fh.write(xml_text)
            tmp_file = Path(fh.name)

        proc = subprocess.run(
            ["schtasks.exe", "/Create", "/TN", task_name, "/XML", str(tmp_file), "/F"],
            timeout=15,
            **_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            if repeat_hours > 0:
                return True, t("sched_installed_ok_repeat", delay=delay_minutes, hours=repeat_hours)
            return True, t("sched_installed_ok", delay=delay_minutes)
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, t("sched_create_failed", code=proc.returncode, detail=detail)
    except Exception as exc:
        return False, t("sched_generic_error", err=exc)
    finally:
        if tmp_file and tmp_file.exists():
            try:
                tmp_file.unlink()
            except OSError:
                pass


def uninstall_task(task_name: str = DEFAULT_TASK_NAME) -> tuple[bool, str]:
    """Delete the Windows Scheduled Task."""
    if os.name != "nt":
        return False, t("sched_windows_only")
    try:
        proc = subprocess.run(
            ["schtasks.exe", "/Delete", "/TN", task_name, "/F"],
            timeout=15,
            **_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return True, t("sched_deleted_ok")
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, t("sched_delete_failed", detail=detail)
    except Exception as exc:
        return False, t("sched_delete_error", err=exc)


def run_task_now(task_name: str = DEFAULT_TASK_NAME) -> tuple[bool, str]:
    """Trigger the registered Scheduled Task immediately for testing."""
    if os.name != "nt":
        return False, t("sched_windows_only")
    try:
        proc = subprocess.run(
            ["schtasks.exe", "/Run", "/TN", task_name],
            timeout=15,
            **_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return True, t("sched_run_ok")
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, t("sched_run_failed", detail=detail)
    except Exception as exc:
        return False, t("sched_run_error", err=exc)


def get_task_status(task_name: str = DEFAULT_TASK_NAME) -> TaskStatus:
    """Query the Scheduled Task locale-independently using XML export + Get-ScheduledTaskInfo."""
    if os.name != "nt":
        return TaskStatus(installed=False, task_name=task_name)

    try:
        proc = subprocess.run(
            ["schtasks.exe", "/Query", "/TN", task_name, "/XML"],
            timeout=15,
            **_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            return TaskStatus(installed=False, task_name=task_name)

        xml_str = proc.stdout.strip()
        # Strip any BOM or encoding mismatch header before ElementTree parses str
        if xml_str.startswith("\ufeff"):
            xml_str = xml_str.lstrip("\ufeff")
        xml_str = re.sub(r'encoding="utf-16"', 'encoding="utf-8"', xml_str, flags=re.IGNORECASE)

        root = ET.fromstring(xml_str)
        enabled_el = root.find(".//t:Settings/t:Enabled", _TASK_NS)
        delay_el = root.find(".//t:Triggers/t:LogonTrigger/t:Delay", _TASK_NS)
        rep_el = root.find(".//t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", _TASK_NS)
        if rep_el is None:
            rep_el = root.find(".//t:Triggers/t:LogonTrigger/t:Repetition/t:Interval", _TASK_NS)
        cmd_el = root.find(".//t:Actions/t:Exec/t:Command", _TASK_NS)
        args_el = root.find(".//t:Actions/t:Exec/t:Arguments", _TASK_NS)

        enabled = (enabled_el.text.strip().lower() != "false") if (enabled_el is not None and enabled_el.text) else True
        delay_min = parse_iso_delay_minutes(delay_el.text if delay_el is not None else None)
        rep_mins = parse_iso_delay_minutes(rep_el.text if rep_el is not None else None)
        repeat_hours = (rep_mins // 60) if (rep_mins is not None and rep_mins >= 60) else 0
        command = (cmd_el.text or "").strip() if cmd_el is not None else ""
        arguments = (args_el.text or "").strip() if args_el is not None else ""

        last_run_time = None
        next_run_time = None
        last_result = None
        try:
            safe_name = task_name.replace("'", "''")
            ps_cmd = (
                f"$i = Get-ScheduledTaskInfo -TaskName '{safe_name}' -ErrorAction SilentlyContinue; "
                "if ($i) { @{ "
                "LastRunTime = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 1999) "
                "{ $i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { $null }; "
                "NextRunTime = if ($i.NextRunTime -and $i.NextRunTime.Year -gt 1999) "
                "{ $i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { $null }; "
                "LastTaskResult = $i.LastTaskResult } | ConvertTo-Json -Compress }"
            )
            ps_proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                timeout=10,
                **_subprocess_kwargs(),
            )
            if ps_proc.returncode == 0 and ps_proc.stdout.strip():
                info = json.loads(ps_proc.stdout.strip())
                if isinstance(info, dict):
                    last_run_time = info.get("LastRunTime")
                    next_run_time = info.get("NextRunTime")
                    if info.get("LastTaskResult") is not None:
                        last_result = int(info["LastTaskResult"])
        except Exception:
            pass

        return TaskStatus(
            installed=True,
            enabled=enabled,
            task_name=task_name,
            delay_minutes=delay_min,
            repeat_interval_hours=repeat_hours,
            command=command,
            arguments=arguments,
            last_run_time=last_run_time,
            next_run_time=next_run_time,
            last_result=last_result,
        )
    except Exception as exc:
        return TaskStatus(installed=False, task_name=task_name, error=str(exc))

"""Windows Task Scheduler integration for silent auto-backup after logon.

Uses a lightweight fixed-location launcher (`%LOCALAPPDATA%\\SaveGuard\\saveguard_launcher.ps1`)
so that even if the SaveGuard folder is moved or deleted, Task Scheduler still runs the
wrapper, records exit code 2, and displays a Windows Toast alert.
"""

from __future__ import annotations

from dataclasses import dataclass, field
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

from .config import PROJECT_ROOT, atomic_write_json
from .i18n import get_language, t


DEFAULT_TASK_NAME = "SaveGuard_AutoBackup"
LAUNCHER_SCRIPT_NAME = "saveguard_launcher.ps1"
LAUNCHER_VBS_NAME = "saveguard_launcher.vbs"
LAUNCHER_CONFIG_NAME = "launcher_target.json"
LAUNCHER_ERROR_LOG_NAME = "launcher_errors.log"
_TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

_RESULT_READY = 0x00041300
_RESULT_RUNNING = 0x00041301
_RESULT_NOT_RUN = 0x00041303
_RESULT_TERMINATED = 0x00041306
_RESULT_FILE_NOT_FOUND = 0x80070002
_RESULT_PATH_NOT_FOUND = 0x80070003
_RESULT_ACCESS_DENIED = 0x80070005
_RESULT_INVALID_EXE = 0x800700C1
_RESULT_REJECTED = 0x800710E0

_LAUNCHER_FILE_ARG_RE = re.compile(r'(?:^|\s)-File\s+(?:"([^"]+)"|(\S+))', re.IGNORECASE)
_LAUNCHER_VBS_ARG_RE = re.compile(r'(?:"([^"]+saveguard_launcher\.vbs)"|(\S+saveguard_launcher\.vbs))', re.IGNORECASE)
_DIRECT_SCRIPT_ARG_RE = re.compile(r'^\s*(?:"([^"]+\.py)"|(\S+\.py))(?:\s|$)', re.IGNORECASE)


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
    working_dir: str = ""
    last_run_time: str | None = None
    next_run_time: str | None = None
    last_result: int | None = None
    error: str | None = None


@dataclass
class TaskHealth:
    """Health evaluation of the Scheduled Task and recent backup freshness."""

    status: str  # "ok", "running", "not_installed", "disabled", "warning", "error"
    issues: list[str] = field(default_factory=list)
    summary: str = ""
    detail: str = ""
    result_code: int | None = None
    result_hint: str = ""
    target_dir: str | None = None
    uses_launcher: bool = False
    needs_repair: bool = False
    stale_hours: float | None = None


def get_launcher_dir(override: Path | None = None) -> Path:
    """Return fixed per-user directory holding the SaveGuard Task Scheduler wrapper."""
    if override is not None:
        return Path(override)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
    return base / "SaveGuard"


def get_launcher_paths(launcher_dir: Path | None = None) -> tuple[Path, Path]:
    """Return `(launcher_ps1_path, launcher_config_json_path)`."""
    base = get_launcher_dir(launcher_dir)
    return base / LAUNCHER_SCRIPT_NAME, base / LAUNCHER_CONFIG_NAME


def get_launcher_vbs_path(launcher_dir: Path | None = None) -> Path:
    """Return path to the silent GUI-subsystem VBScript shim that prevents console flashes."""
    return get_launcher_dir(launcher_dir) / LAUNCHER_VBS_NAME


def resolve_wscript_executable() -> Path | None:
    """Locate Windows Script Host GUI executable (`wscript.exe`), or None if unavailable."""
    if os.name != "nt":
        return None
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(system_root) / "System32" / "wscript.exe"
    if candidate.exists():
        return candidate
    return None


def resolve_powershell_executable() -> Path:
    """Locate Windows PowerShell 5.1 executable."""
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.exists():
        return candidate
    return Path("powershell.exe")


def build_launcher_vbs_script() -> str:
    """Build a tiny GUI-subsystem VBScript shim that runs `saveguard_launcher.ps1` with zero console flash."""
    return (
        "Option Explicit\r\n"
        "Dim fso, sh, scriptDir, ps1Path, psExe, cmd, rc\r\n"
        'Set fso = CreateObject("Scripting.FileSystemObject")\r\n'
        'Set sh = CreateObject("WScript.Shell")\r\n'
        "scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)\r\n"
        'ps1Path = fso.BuildPath(scriptDir, "saveguard_launcher.ps1")\r\n'
        'psExe = sh.ExpandEnvironmentStrings("%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe")\r\n'
        'If Not fso.FileExists(psExe) Then psExe = "powershell.exe"\r\n'
        'cmd = """" & psExe & """ -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & ps1Path & """"\r\n'
        "rc = sh.Run(cmd, 0, True)\r\n"
        "WScript.Quit rc\r\n"
    )


def build_launcher_ps_script() -> str:
    """Build the self-contained PowerShell wrapper script stored in `%LOCALAPPDATA%\\SaveGuard`."""
    return r"""# SaveGuard Task Scheduler Protected Launcher
# Automatically checks target paths and shows a Windows Toast notification if the
# SaveGuard folder was moved, deleted, or crashed before starting.

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfgPath = Join-Path $scriptDir 'launcher_target.json'
$errLogPath = Join-Path $scriptDir 'launcher_errors.log'
$toastAppId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'

function Write-LauncherError([string]$msg) {
    try {
        $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
        Add-Content -Path $errLogPath -Value "[$stamp] $msg" -Encoding UTF8
    } catch {}
}

function Show-LauncherToast([string]$title, [string]$body) {
    if ($env:SAVEGUARD_NO_TOAST -eq '1') { return }
    try {
        [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
        [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
        $tEsc = [System.Security.SecurityElement]::Escape($title)
        $bEsc = [System.Security.SecurityElement]::Escape($body)
        $xml = "<toast><visual><binding template='ToastGeneric'><text>$tEsc</text><text>$bEsc</text></binding></visual></toast>"
        $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
        $doc.LoadXml($xml)
        $toast = New-Object Windows.UI.Notifications.ToastNotification $doc
        $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($toastAppId)
        $notifier.Show($toast)
    } catch {}
}

function Get-Msg([string]$lang, [string]$key, [string]$arg = '') {
    $isTr = ($lang -eq 'tr')
    switch ($key) {
        'title' {
            if ($isTr) { return 'SaveGuard — Otomatik Yedekleme Hatası' }
            return 'SaveGuard — Auto-Backup Error'
        }
        'cfg_missing' {
            if ($isTr) { return "Başlatıcı yapılandırması bulunamadı: $arg`nLütfen SaveGuard ayarlarından görevi onarın." }
            return "Launcher configuration not found: $arg`nPlease repair the task in SaveGuard Settings."
        }
        'cfg_invalid' {
            if ($isTr) { return "Başlatıcı yapılandırması okunamadı: $arg`nLütfen SaveGuard ayarlarından görevi onarın." }
            return "Launcher configuration is unreadable: $arg`nPlease repair the task in SaveGuard Settings."
        }
        'cmd_missing' {
            if ($isTr) { return "SaveGuard dosyası bulunamadı (klasör taşınmış olabilir):`n$arg`nLütfen SaveGuard ayarlarından görevi onarın." }
            return "SaveGuard executable not found (folder may have moved):`n$arg`nPlease repair the task in SaveGuard Settings."
        }
        'script_missing' {
            if ($isTr) { return "SaveGuard yedekleme betiği bulunamadı (klasör taşınmış olabilir):`n$arg`nLütfen SaveGuard ayarlarından görevi onarın." }
            return "SaveGuard backup script not found (folder may have moved):`n$arg`nPlease repair the task in SaveGuard Settings."
        }
        'start_fail' {
            if ($isTr) { return "Yedekleme işlemi başlatılamadı: $arg" }
            return "Failed to start backup process: $arg"
        }
        'crash_exit' {
            if ($isTr) { return "Yedekleme beklenmedik şekilde sonlandı (kod: $arg).`nAyrıntılar için SaveGuard loglarına veya launcher_errors.log dosyasına bakın." }
            return "Backup exited unexpectedly (code: $arg).`nCheck SaveGuard logs or launcher_errors.log for details."
        }
    }
    return $arg
}

$lang = 'en'
if (-not (Test-Path -LiteralPath $cfgPath)) {
    $msg = Get-Msg $lang 'cfg_missing' $cfgPath
    Write-LauncherError $msg
    Show-LauncherToast (Get-Msg $lang 'title') $msg
    exit 2
}

try {
    $raw = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8
    $target = $raw | ConvertFrom-Json
    if ($target.language -eq 'tr') { $lang = 'tr' }
} catch {
    $msg = Get-Msg $lang 'cfg_invalid' $_.Exception.Message
    Write-LauncherError $msg
    Show-LauncherToast (Get-Msg $lang 'title') $msg
    exit 2
}

$mode = if ($target.mode) { [string]$target.mode } else { 'python' }
$cmd = [string]$target.command
$scriptPath = [string]$target.script
$workDir = [string]$target.working_dir

if (-not $cmd -or -not (Test-Path -LiteralPath $cmd)) {
    $msg = Get-Msg $lang 'cmd_missing' $cmd
    Write-LauncherError $msg
    Show-LauncherToast (Get-Msg $lang 'title') $msg
    exit 2
}

if ($mode -eq 'python' -and (-not $scriptPath -or -not (Test-Path -LiteralPath $scriptPath))) {
    $msg = Get-Msg $lang 'script_missing' $scriptPath
    Write-LauncherError $msg
    Show-LauncherToast (Get-Msg $lang 'title') $msg
    exit 2
}

$argParts = New-Object System.Collections.Generic.List[string]
if ($mode -eq 'python') {
    $argParts.Add('"' + $scriptPath + '"')
}
if ($null -ne $target.args) {
    foreach ($a in $target.args) {
        $s = [string]$a
        if ($s -match '\s') {
            $argParts.Add('"' + ($s -replace '"', '\"') + '"')
        } else {
            $argParts.Add($s)
        }
    }
}

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $cmd
$psi.Arguments = ($argParts -join ' ')
$psi.UseShellExecute = $false
$psi.CreateNoWindow = $true
if ($workDir -and (Test-Path -LiteralPath $workDir)) {
    $psi.WorkingDirectory = $workDir
} else {
    $psi.WorkingDirectory = Split-Path -Parent $cmd
}

try {
    $proc = [System.Diagnostics.Process]::Start($psi)
    if ($null -eq $proc) {
        throw 'Process.Start returned null.'
    }
    $proc.WaitForExit()
    $exitCode = $proc.ExitCode
} catch {
    $msg = Get-Msg $lang 'start_fail' $_.Exception.Message
    Write-LauncherError $msg
    Show-LauncherToast (Get-Msg $lang 'title') $msg
    exit 2
}

# Exit codes 1 (per-game backup error) and 3 (global runner crash) already show toasts inside run_backup.py.
if ($exitCode -ne 0 -and $exitCode -ne 1 -and $exitCode -ne 3) {
    $msg = Get-Msg $lang 'crash_exit' ([string]$exitCode)
    Write-LauncherError $msg
    Show-LauncherToast (Get-Msg $lang 'title') $msg
}

exit $exitCode
"""


def write_launcher_files(
    *,
    working_dir: Path | None = None,
    python_exe: Path | None = None,
    script_path: Path | None = None,
    frozen_exe: Path | None = None,
    language: str | None = None,
    launcher_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Write the protected launcher script (`utf-8-sig` for PS 5.1) and JSON target config."""
    launcher_ps1, launcher_cfg = get_launcher_paths(launcher_dir)
    launcher_ps1.parent.mkdir(parents=True, exist_ok=True)

    is_frozen = frozen_exe is not None or (
        python_exe is None and script_path is None and getattr(sys, "frozen", False)
    )
    if is_frozen:
        exe_path = Path(frozen_exe) if frozen_exe else Path(sys.executable).resolve()
        root = Path(working_dir) if working_dir else exe_path.parent
        payload = {
            "mode": "frozen",
            "command": str(exe_path),
            "script": "",
            "working_dir": str(root),
            "args": ["--backup", "--silent", "--notify"],
            "language": (language or get_language() or "en").lower(),
            "installed_at": datetime.now().isoformat(timespec="seconds"),
        }
    else:
        root = Path(working_dir) if working_dir else PROJECT_ROOT
        py_exe = Path(python_exe) if python_exe else resolve_pythonw_executable(root)
        runner = Path(script_path) if script_path else (root / "app" / "run_backup.py")
        payload = {
            "mode": "python",
            "command": str(py_exe),
            "script": str(runner),
            "working_dir": str(root),
            "args": ["--silent", "--notify"],
            "language": (language or get_language() or "en").lower(),
            "installed_at": datetime.now().isoformat(timespec="seconds"),
        }

    tmp_ps1 = launcher_ps1.with_suffix(".ps1.tmp")
    tmp_ps1.write_text(build_launcher_ps_script(), encoding="utf-8-sig")
    os.replace(tmp_ps1, launcher_ps1)

    launcher_vbs = get_launcher_vbs_path(launcher_dir)
    tmp_vbs = launcher_vbs.with_suffix(".vbs.tmp")
    tmp_vbs.write_text(build_launcher_vbs_script(), encoding="utf-16")
    os.replace(tmp_vbs, launcher_vbs)

    atomic_write_json(launcher_cfg, payload)
    return launcher_ps1, launcher_cfg


def _norm_win_path(raw: str | Path) -> str:
    text = str(raw).strip().strip('"')
    if not text:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(text)))


def update_launcher_language(
    language: str,
    *,
    project_root: Path | None = None,
    launcher_dir: Path | None = None,
) -> bool:
    """Update the language stored in `launcher_target.json` if it points to this project."""
    _, cfg_path = get_launcher_paths(launcher_dir)
    if not cfg_path.exists():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        root = Path(project_root) if project_root else PROJECT_ROOT
        cfg_wd = str(data.get("working_dir") or "").strip()
        if cfg_wd and _norm_win_path(cfg_wd) != _norm_win_path(root):
            return False
        data["language"] = (language or "en").strip().lower()
        atomic_write_json(cfg_path, data)
        return True
    except Exception:
        return False


def _extract_launcher_vbs_path(arguments: str) -> str | None:
    if not arguments:
        return None
    m = _LAUNCHER_VBS_ARG_RE.search(arguments)
    if not m:
        return None
    cand = (m.group(1) or m.group(2) or "").strip()
    if cand.lower().endswith(LAUNCHER_VBS_NAME.lower()):
        return cand
    return None


def _extract_launcher_script_path(arguments: str) -> str | None:
    if not arguments:
        return None
    m = _LAUNCHER_FILE_ARG_RE.search(arguments)
    if not m:
        return None
    cand = (m.group(1) or m.group(2) or "").strip()
    if cand.lower().endswith(LAUNCHER_SCRIPT_NAME.lower()):
        return cand
    return None


def _extract_direct_script_path(arguments: str) -> str | None:
    if not arguments:
        return None
    m = _DIRECT_SCRIPT_ARG_RE.search(arguments)
    if m:
        return (m.group(1) or m.group(2) or "").strip()
    return None


def describe_task_result(code: int | None) -> str:
    """Translate a Windows Task Scheduler `LastTaskResult` code into a localized description."""
    if code is None:
        return ""
    u = int(code) & 0xFFFFFFFF
    hex_str = f"0x{u:08X}"
    if u == 0:
        return t("sched_res_0")
    if u == _RESULT_READY:
        return t("sched_res_ready")
    if u == _RESULT_RUNNING:
        return t("sched_res_running")
    if u == _RESULT_NOT_RUN:
        return t("sched_res_not_run")
    if u == _RESULT_TERMINATED:
        return t("sched_res_terminated")
    if u == 1:
        return t("sched_res_backup_warn")
    if u == 2:
        return t("sched_res_missing_target")
    if u == 3:
        return t("sched_res_crash")
    if u == _RESULT_FILE_NOT_FOUND:
        return t("sched_res_file_not_found", hex=hex_str)
    if u == _RESULT_PATH_NOT_FOUND:
        return t("sched_res_path_not_found", hex=hex_str)
    if u == _RESULT_ACCESS_DENIED:
        return t("sched_res_access_denied", hex=hex_str)
    if u == _RESULT_INVALID_EXE:
        return t("sched_res_invalid_exe", hex=hex_str)
    if u == _RESULT_REJECTED:
        return t("sched_res_rejected", hex=hex_str)
    return t("sched_res_unknown", code=code, hex=hex_str)


def compute_stale_backup_hours(
    last_run_at: str | None,
    repeat_interval_hours: int,
    *,
    now: datetime | None = None,
) -> float | None:
    """Return elapsed hours if the backup schedule appears overdue, otherwise None."""
    if not last_run_at or repeat_interval_hours <= 0:
        return None
    try:
        parsed = datetime.fromisoformat(last_run_at.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
    except ValueError:
        return None
    ref = now or datetime.now()
    elapsed_hours = (ref - parsed).total_seconds() / 3600.0
    threshold = max(repeat_interval_hours * 3.0, 6.0)
    if elapsed_hours > threshold:
        return elapsed_hours
    return None


def evaluate_task_health(
    st: TaskStatus,
    *,
    project_root: Path | None = None,
    last_run_at: str | None = None,
    repeat_interval_hours: int | None = None,
    now: datetime | None = None,
    launcher_dir: Path | None = None,
) -> TaskHealth:
    """Evaluate scheduled task paths, launcher integrity, last result code, and freshness."""
    if not st.installed:
        return TaskHealth(
            status="not_installed",
            issues=["not_installed"],
            summary=t("sched_inactive_short"),
            detail=t("sched_detail_inactive"),
        )

    root = Path(project_root) if project_root else PROJECT_ROOT
    norm_root = _norm_win_path(root)
    issues: list[str] = []
    details: list[str] = []
    hard_error = False
    has_warning = False
    target_dir: str | None = None
    uses_launcher = False

    if not st.enabled:
        issues.append("disabled")
        details.append(t("sched_issue_disabled"))

    launcher_vbs_str = _extract_launcher_vbs_path(st.arguments)
    launcher_script_str = _extract_launcher_script_path(st.arguments)
    if launcher_vbs_str or launcher_script_str:
        uses_launcher = True
        if launcher_vbs_str:
            launcher_vbs = Path(launcher_vbs_str)
            launcher_ps1 = launcher_vbs.parent / LAUNCHER_SCRIPT_NAME
            cfg_path = launcher_vbs.parent / LAUNCHER_CONFIG_NAME
            missing_wrapper = (not launcher_vbs.exists())
        else:
            launcher_vbs = None
            launcher_ps1 = Path(launcher_script_str)
            cfg_path = launcher_ps1.parent / LAUNCHER_CONFIG_NAME
            missing_wrapper = False

        if missing_wrapper and launcher_vbs is not None:
            issues.append("missing_command")
            details.append(t("sched_issue_missing_cmd", path=str(launcher_vbs)))
            hard_error = True
        elif not launcher_ps1.exists():
            issues.append("missing_command")
            details.append(t("sched_issue_missing_cmd", path=str(launcher_ps1)))
            hard_error = True
        elif not cfg_path.exists():
            issues.append("launcher_config_missing")
            details.append(t("sched_issue_launcher_cfg", path=str(cfg_path)))
            hard_error = True
        else:
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    raise ValueError("not a JSON object")
            except Exception:
                issues.append("launcher_config_missing")
                details.append(t("sched_issue_launcher_cfg", path=str(cfg_path)))
                hard_error = True
            else:
                mode = str(cfg.get("mode") or "python").strip().lower()
                cmd_str = str(cfg.get("command") or "").strip()
                scr_str = str(cfg.get("script") or "").strip()
                wd_str = str(cfg.get("working_dir") or "").strip()
                target_dir = wd_str or (str(Path(scr_str).parent.parent) if scr_str else None)

                if not cmd_str or not Path(cmd_str).exists():
                    issues.append("missing_command")
                    details.append(t("sched_issue_missing_cmd", path=cmd_str or "(empty)"))
                    hard_error = True
                if mode == "python" and (not scr_str or not Path(scr_str).exists()):
                    issues.append("missing_script")
                    details.append(t("sched_issue_missing_script", path=scr_str or "(empty)"))
                    hard_error = True
                if wd_str and _norm_win_path(wd_str) != norm_root:
                    issues.append("path_mismatch")
                    details.append(t("sched_issue_path_mismatch", found=wd_str, expected=str(root)))
                    hard_error = True
    else:
        cmd_str = st.command.strip().strip('"')
        scr_str = _extract_direct_script_path(st.arguments)
        wd_str = st.working_dir.strip().strip('"')
        if wd_str:
            target_dir = wd_str
        elif scr_str:
            p_scr = Path(scr_str)
            target_dir = str(p_scr.parent.parent if p_scr.parent.name.lower() == "app" else p_scr.parent)
        elif cmd_str:
            target_dir = str(Path(cmd_str).parent)

        if not cmd_str or not Path(cmd_str).exists():
            issues.append("missing_command")
            details.append(t("sched_issue_missing_cmd", path=cmd_str or "(empty)"))
            hard_error = True
        if scr_str and not Path(scr_str).exists():
            issues.append("missing_script")
            details.append(t("sched_issue_missing_script", path=scr_str))
            hard_error = True
        if target_dir and _norm_win_path(target_dir) != norm_root:
            issues.append("path_mismatch")
            details.append(t("sched_issue_path_mismatch", found=target_dir, expected=str(root)))
            hard_error = True
        issues.append("legacy_direct_task")
        details.append(t("sched_issue_legacy"))
        has_warning = True

    result_hint = describe_task_result(st.last_result)
    u_code = (int(st.last_result) & 0xFFFFFFFF) if st.last_result is not None else None
    is_running = (u_code == _RESULT_RUNNING)
    if u_code is not None and u_code not in (0, _RESULT_READY, _RESULT_RUNNING, _RESULT_NOT_RUN):
        if u_code == _RESULT_TERMINATED:
            issues.append("last_run_terminated")
            details.append(t("sched_issue_last_terminated", hint=result_hint))
            has_warning = True
        elif u_code == 1:
            issues.append("last_run_failed")
            details.append(t("sched_issue_last_warn", hint=result_hint))
            has_warning = True
        else:
            issues.append("last_run_failed")
            details.append(t("sched_issue_last_failed", hint=result_hint))
            hard_error = True

    eff_repeat = st.repeat_interval_hours if repeat_interval_hours is None else max(0, int(repeat_interval_hours))
    stale_hours = compute_stale_backup_hours(last_run_at, eff_repeat, now=now)
    if stale_hours is not None:
        issues.append("stale_backup")
        details.append(t("sched_issue_stale", hours=int(stale_hours), interval=eff_repeat))
        has_warning = True

    repair_issues = {
        "disabled",
        "missing_command",
        "missing_script",
        "path_mismatch",
        "launcher_config_missing",
        "legacy_direct_task",
    }
    needs_repair = any(i in repair_issues for i in issues)

    if hard_error:
        status = "error"
    elif not st.enabled:
        status = "disabled"
    elif has_warning:
        status = "warning"
    elif is_running:
        status = "running"
    else:
        status = "ok"

    summary = details[0] if details else ""
    detail = "\n".join(details)
    return TaskHealth(
        status=status,
        issues=issues,
        summary=summary,
        detail=detail,
        result_code=st.last_result,
        result_hint=result_hint,
        target_dir=target_dir,
        uses_launcher=uses_launcher,
        needs_repair=needs_repair,
        stale_hours=stale_hours,
    )


def _subprocess_kwargs(*, encoding: str | None = None) -> dict:
    enc = encoding or ("oem" if os.name == "nt" else "utf-8")
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": enc,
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
    launcher_script: Path | None = None,
    launcher_vbs: Path | None = None,
    powershell_exe: Path | None = None,
    wscript_exe: Path | None = None,
) -> str:
    """Build a Windows Task Scheduler v1.2 XML definition (logon + delay, plus optional hourly TimeTrigger).

    Supports:
    - Silent GUI-subsystem launcher mode (`launcher_vbs=...`, zero console flash, survives folder moves).
    - Direct PowerShell launcher fallback (`launcher_script=...`).
    - Direct Python mode (`pythonw.exe "app\\run_backup.py" --silent --notify`).
    - Standalone PyInstaller executable mode (`SaveGuard.exe --backup --silent --notify`).
    """
    delay = max(1, int(delay_minutes))
    repeat_hours = max(0, int(repeat_interval_hours))
    if launcher_vbs is not None:
        ws_path = Path(wscript_exe) if wscript_exe else (resolve_wscript_executable() or Path("wscript.exe"))
        l_vbs = Path(launcher_vbs)
        exec_cmd = str(ws_path)
        args = f'//B //Nologo "{l_vbs}"'
        root = Path(working_dir) if working_dir else l_vbs.parent
    elif launcher_script is not None:
        ps_path = Path(powershell_exe) if powershell_exe else resolve_powershell_executable()
        l_script = Path(launcher_script)
        exec_cmd = str(ps_path)
        args = f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "{l_script}"'
        root = Path(working_dir) if working_dir else l_script.parent
    else:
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
    use_launcher: bool = True,
    launcher_dir: Path | None = None,
    language: str | None = None,
) -> tuple[bool, str]:
    """Create or update the Windows Scheduled Task without needing Admin rights."""
    if os.name != "nt":
        return False, t("sched_windows_only")

    repeat_hours = max(0, int(repeat_interval_hours))
    launcher_script: Path | None = None
    launcher_vbs: Path | None = None
    ws_exe: Path | None = None
    try:
        if use_launcher:
            launcher_script, _ = write_launcher_files(
                working_dir=project_root,
                language=language,
                launcher_dir=launcher_dir,
            )
            ws_exe = resolve_wscript_executable()
            if ws_exe is not None:
                launcher_vbs = get_launcher_vbs_path(launcher_dir)
    except Exception as exc:
        return False, t("sched_generic_error", err=exc)

    xml_text = build_task_xml(
        delay_minutes=delay_minutes,
        repeat_interval_hours=repeat_hours,
        working_dir=(launcher_script.parent if launcher_script else project_root),
        launcher_script=(None if launcher_vbs is not None else launcher_script),
        launcher_vbs=launcher_vbs,
        wscript_exe=ws_exe,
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
            if use_launcher:
                if repeat_hours > 0:
                    return True, t("sched_installed_launcher_ok_repeat", delay=delay_minutes, hours=repeat_hours)
                return True, t("sched_installed_launcher_ok", delay=delay_minutes)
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


def uninstall_task(
    task_name: str = DEFAULT_TASK_NAME,
    *,
    launcher_dir: Path | None = None,
    remove_launcher: bool | None = None,
) -> tuple[bool, str]:
    """Delete the Windows Scheduled Task (and its launcher files when appropriate)."""
    if os.name != "nt":
        return False, t("sched_windows_only")
    try:
        proc = subprocess.run(
            ["schtasks.exe", "/Delete", "/TN", task_name, "/F"],
            timeout=15,
            **_subprocess_kwargs(),
        )
        should_remove = (
            remove_launcher
            if remove_launcher is not None
            else (task_name == DEFAULT_TASK_NAME or launcher_dir is not None)
        )
        if proc.returncode == 0:
            if should_remove:
                launcher_ps1, launcher_cfg = get_launcher_paths(launcher_dir)
                launcher_vbs = get_launcher_vbs_path(launcher_dir)
                for fp in (launcher_ps1, launcher_vbs, launcher_cfg):
                    try:
                        if fp.exists():
                            fp.unlink()
                    except OSError:
                        pass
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


def _query_task_via_powershell(task_name: str) -> tuple[bool, str | None, str | None, str | None, int | None]:
    """Fetch task XML + runtime info in a single UTF-8 PowerShell call (lossless Unicode paths)."""
    safe_name = task_name.replace("'", "''")
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        f"$t = Get-ScheduledTask -TaskName '{safe_name}' -ErrorAction SilentlyContinue; "
        "if (-not $t) { exit 0 }; "
        f"$xml = Export-ScheduledTask -TaskName '{safe_name}' -ErrorAction SilentlyContinue; "
        f"$i = Get-ScheduledTaskInfo -TaskName '{safe_name}' -ErrorAction SilentlyContinue; "
        "@{ "
        "Xml = $xml; "
        "LastRunTime = if ($i -and $i.LastRunTime -and $i.LastRunTime.Year -gt 1999) "
        "{ $i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { $null }; "
        "NextRunTime = if ($i -and $i.NextRunTime -and $i.NextRunTime.Year -gt 1999) "
        "{ $i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { $null }; "
        "LastTaskResult = if ($i) { $i.LastTaskResult } else { $null } "
        "} | ConvertTo-Json -Compress -Depth 3"
    )
    ps_proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        timeout=12,
        **_subprocess_kwargs(encoding="utf-8"),
    )
    if ps_proc.returncode != 0:
        return False, None, None, None, None
    out = ps_proc.stdout.strip()
    if not out:
        return True, None, None, None, None
    info = json.loads(out)
    if not isinstance(info, dict):
        return False, None, None, None, None
    xml_str = info.get("Xml")
    if not isinstance(xml_str, str) or not xml_str.strip():
        return False, None, None, None, None
    last_result = int(info["LastTaskResult"]) if info.get("LastTaskResult") is not None else None
    return True, xml_str, info.get("LastRunTime"), info.get("NextRunTime"), last_result


def get_task_status(task_name: str = DEFAULT_TASK_NAME) -> TaskStatus:
    """Query the Scheduled Task locale-independently using a single UTF-8 PowerShell call (with OEM schtasks fallback)."""
    if os.name != "nt":
        return TaskStatus(installed=False, task_name=task_name)

    try:
        xml_str: str | None = None
        last_run_time: str | None = None
        next_run_time: str | None = None
        last_result: int | None = None

        ps_ok = False
        try:
            ps_ok, xml_str, last_run_time, next_run_time, last_result = _query_task_via_powershell(task_name)
        except Exception:
            ps_ok = False

        if ps_ok and xml_str is None:
            return TaskStatus(installed=False, task_name=task_name)

        if not ps_ok:
            proc = subprocess.run(
                ["schtasks.exe", "/Query", "/TN", task_name, "/XML"],
                timeout=15,
                **_subprocess_kwargs(),
            )
            if proc.returncode != 0:
                return TaskStatus(installed=False, task_name=task_name)
            xml_str = proc.stdout

        xml_clean = (xml_str or "").strip()
        if xml_clean.startswith("\ufeff"):
            xml_clean = xml_clean.lstrip("\ufeff")
        xml_clean = re.sub(r'encoding="utf-16"', 'encoding="utf-8"', xml_clean, flags=re.IGNORECASE)

        root = ET.fromstring(xml_clean)
        enabled_el = root.find(".//t:Settings/t:Enabled", _TASK_NS)
        delay_el = root.find(".//t:Triggers/t:LogonTrigger/t:Delay", _TASK_NS)
        rep_el = root.find(".//t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", _TASK_NS)
        if rep_el is None:
            rep_el = root.find(".//t:Triggers/t:LogonTrigger/t:Repetition/t:Interval", _TASK_NS)
        cmd_el = root.find(".//t:Actions/t:Exec/t:Command", _TASK_NS)
        args_el = root.find(".//t:Actions/t:Exec/t:Arguments", _TASK_NS)
        wd_el = root.find(".//t:Actions/t:Exec/t:WorkingDirectory", _TASK_NS)

        enabled = (enabled_el.text.strip().lower() != "false") if (enabled_el is not None and enabled_el.text) else True
        delay_min = parse_iso_delay_minutes(delay_el.text if delay_el is not None else None)
        rep_mins = parse_iso_delay_minutes(rep_el.text if rep_el is not None else None)
        repeat_hours = (rep_mins // 60) if (rep_mins is not None and rep_mins >= 60) else 0
        command = (cmd_el.text or "").strip() if cmd_el is not None else ""
        arguments = (args_el.text or "").strip() if args_el is not None else ""
        working_dir = (wd_el.text or "").strip() if wd_el is not None else ""

        return TaskStatus(
            installed=True,
            enabled=enabled,
            task_name=task_name,
            delay_minutes=delay_min,
            repeat_interval_hours=repeat_hours,
            command=command,
            arguments=arguments,
            working_dir=working_dir,
            last_run_time=last_run_time,
            next_run_time=next_run_time,
            last_result=last_result,
        )
    except Exception as exc:
        return TaskStatus(installed=False, task_name=task_name, error=str(exc))

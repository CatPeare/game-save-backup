"""Tests for Windows Task Scheduler XML generation, protected launcher, health checks, and crash handling."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from src.i18n import set_language
from src.scheduler import (
    LAUNCHER_ERROR_LOG_NAME,
    TaskStatus,
    build_task_xml,
    compute_stale_backup_hours,
    describe_task_result,
    evaluate_task_health,
    get_launcher_vbs_path,
    get_task_status,
    install_task,
    parse_iso_delay_minutes,
    resolve_wscript_executable,
    uninstall_task,
    update_launcher_language,
    write_launcher_files,
)


def test_parse_iso_delay_minutes():
    assert parse_iso_delay_minutes("PT5M") == 5
    assert parse_iso_delay_minutes("PT15M") == 15
    assert parse_iso_delay_minutes("PT1H30M") == 90
    assert parse_iso_delay_minutes(None) is None


def test_build_task_xml_contains_logon_delay_and_least_privilege(tmp_path: Path):
    xml_str = build_task_xml(
        delay_minutes=5,
        repeat_interval_hours=2,
        python_exe=tmp_path / "pythonw.exe",
        script_path=tmp_path / "run_backup.py",
        working_dir=tmp_path,
        user_id=r"TESTPC\Talha",
    )
    xml_utf8 = xml_str.replace('encoding="UTF-16"', 'encoding="UTF-8"')
    root = ET.fromstring(xml_utf8)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    assert root.findtext(".//t:Triggers/t:LogonTrigger/t:Delay", namespaces=ns) == "PT5M"
    assert root.findtext(".//t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", namespaces=ns) == "PT2H"
    assert root.findtext(".//t:Triggers/t:TimeTrigger/t:StartBoundary", namespaces=ns) is not None
    assert root.findtext(".//t:Principals/t:Principal/t:RunLevel", namespaces=ns) == "LeastPrivilege"
    assert root.findtext(".//t:Settings/t:DisallowStartIfOnBatteries", namespaces=ns) == "false"
    assert root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns).endswith("pythonw.exe")
    assert "--silent --notify" in (root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns) or "")

    # Verify repeat_interval_hours=0 omits TimeTrigger block
    xml_no_rep = build_task_xml(delay_minutes=5, repeat_interval_hours=0, working_dir=tmp_path, user_id=r"TESTPC\Talha")
    root_no_rep = ET.fromstring(xml_no_rep.replace('encoding="UTF-16"', 'encoding="UTF-8"'))
    assert root_no_rep.find(".//t:Triggers/t:TimeTrigger", namespaces=ns) is None


def test_build_task_xml_frozen_exe_mode(tmp_path: Path):
    exe_path = tmp_path / "SaveGuard.exe"
    xml_str = build_task_xml(
        delay_minutes=5,
        frozen_exe=exe_path,
        user_id=r"TESTPC\Talha",
    )
    xml_utf8 = xml_str.replace('encoding="UTF-16"', 'encoding="UTF-8"')
    root = ET.fromstring(xml_utf8)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    assert root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns) == str(exe_path)
    assert root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns) == "--backup --silent --notify"


def test_build_task_xml_launcher_mode(tmp_path: Path):
    launcher_ps1 = tmp_path / "saveguard_launcher.ps1"
    ps_exe = tmp_path / "powershell.exe"
    xml_str = build_task_xml(
        delay_minutes=5,
        repeat_interval_hours=2,
        launcher_script=launcher_ps1,
        powershell_exe=ps_exe,
        user_id=r"TESTPC\Talha",
    )
    root = ET.fromstring(xml_str.replace('encoding="UTF-16"', 'encoding="UTF-8"'))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    assert root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns) == str(ps_exe)
    args = root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns) or ""
    assert "-File" in args and str(launcher_ps1) in args
    assert root.findtext(".//t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns) == str(tmp_path)


def test_build_task_xml_silent_vbs_launcher_mode(tmp_path: Path):
    launcher_vbs = tmp_path / "saveguard_launcher.vbs"
    ws_exe = tmp_path / "wscript.exe"
    xml_str = build_task_xml(
        delay_minutes=5,
        repeat_interval_hours=2,
        launcher_vbs=launcher_vbs,
        wscript_exe=ws_exe,
        user_id=r"TESTPC\Talha",
    )
    root = ET.fromstring(xml_str.replace('encoding="UTF-16"', 'encoding="UTF-8"'))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    assert root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns) == str(ws_exe)
    args = root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns) or ""
    assert "//B //Nologo" in args and str(launcher_vbs) in args
    assert root.findtext(".//t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns) == str(tmp_path)


def test_describe_task_result_signed_and_unsigned():
    set_language("en")
    assert "Success" in describe_task_result(0)
    assert "0x80070002" in describe_task_result(2147942402)
    assert "0x80070002" in describe_task_result(-2147024894)
    assert "exit 1" in describe_task_result(1)
    assert "exit 2" in describe_task_result(2)
    assert "exit 3" in describe_task_result(3)
    assert "0x41301" in describe_task_result(267009)
    assert "0x41303" in describe_task_result(267011)
    assert "0x41306" in describe_task_result(267014)


def test_evaluate_task_health_scenarios(tmp_path: Path):
    set_language("en")
    proj = tmp_path / "project"
    (proj / "app").mkdir(parents=True)
    py_exe = proj / "pythonw.exe"
    py_exe.write_text("", encoding="utf-8")
    runner = proj / "app" / "run_backup.py"
    runner.write_text("", encoding="utf-8")
    l_dir = tmp_path / "launcher"

    ps1, cfg = write_launcher_files(
        working_dir=proj,
        python_exe=py_exe,
        script_path=runner,
        language="en",
        launcher_dir=l_dir,
    )
    assert ps1.read_bytes().startswith(b"\xef\xbb\xbf")

    now = datetime(2026, 12, 25, 23, 0, 0)
    recent = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    stale = (now - timedelta(hours=10)).isoformat(timespec="seconds")

    # 1. Healthy launcher task
    st_ok = TaskStatus(
        installed=True,
        enabled=True,
        delay_minutes=5,
        repeat_interval_hours=2,
        command="powershell.exe",
        arguments=f'-NoProfile -WindowStyle Hidden -File "{ps1}"',
        last_result=0,
    )
    h_ok = evaluate_task_health(st_ok, project_root=proj, last_run_at=recent, repeat_interval_hours=2, now=now)
    assert h_ok.status == "ok"
    assert h_ok.uses_launcher is True
    assert h_ok.needs_repair is False
    assert h_ok.issues == []

    # 2. Stale backup warning
    h_stale = evaluate_task_health(st_ok, project_root=proj, last_run_at=stale, repeat_interval_hours=2, now=now)
    assert h_stale.status == "warning"
    assert "stale_backup" in h_stale.issues
    assert compute_stale_backup_hours(stale, 2, now=now) > 6.0

    # 3. Moved folder detected via path mismatch + missing files
    other = tmp_path / "moved_project"
    other.mkdir()
    h_moved = evaluate_task_health(st_ok, project_root=other, last_run_at=recent, repeat_interval_hours=2, now=now)
    assert h_moved.status == "error"
    assert "path_mismatch" in h_moved.issues
    assert h_moved.needs_repair is True

    # 4. Legacy direct task pointing to non-existent folder with 0x80070002
    missing_dir = tmp_path / "deleted_gate_away"
    st_legacy_bad = TaskStatus(
        installed=True,
        enabled=True,
        delay_minutes=5,
        repeat_interval_hours=2,
        command=str(missing_dir / "pythonw.exe"),
        arguments=f'"{missing_dir / "app" / "run_backup.py"}" --silent --notify',
        working_dir=str(missing_dir),
        last_result=2147942402,
    )
    h_legacy_bad = evaluate_task_health(st_legacy_bad, project_root=proj, now=now)
    assert h_legacy_bad.status == "error"
    assert {"missing_command", "missing_script", "path_mismatch", "legacy_direct_task", "last_run_failed"}.issubset(
        set(h_legacy_bad.issues)
    )
    assert h_legacy_bad.needs_repair is True

    # 5. Legacy direct task with valid paths still suggests upgrading to protected launcher
    st_legacy_ok = TaskStatus(
        installed=True,
        enabled=True,
        delay_minutes=5,
        repeat_interval_hours=2,
        command=str(py_exe),
        arguments=f'"{runner}" --silent --notify',
        working_dir=str(proj),
        last_result=0,
    )
    h_legacy_ok = evaluate_task_health(st_legacy_ok, project_root=proj, last_run_at=recent, now=now)
    assert h_legacy_ok.status == "warning"
    assert h_legacy_ok.issues == ["legacy_direct_task"]
    assert h_legacy_ok.needs_repair is True

    # 6. Exit code 1 -> warning
    st_warn = TaskStatus(
        installed=True,
        enabled=True,
        delay_minutes=5,
        repeat_interval_hours=2,
        command="powershell.exe",
        arguments=f'-File "{ps1}"',
        last_result=1,
    )
    h_warn = evaluate_task_health(st_warn, project_root=proj, last_run_at=recent, now=now)
    assert h_warn.status == "warning"
    assert "last_run_failed" in h_warn.issues

    # 7. Disabled task
    st_dis = TaskStatus(
        installed=True,
        enabled=False,
        delay_minutes=5,
        repeat_interval_hours=2,
        command="powershell.exe",
        arguments=f'-File "{ps1}"',
        last_result=0,
    )
    h_dis = evaluate_task_health(st_dis, project_root=proj, last_run_at=recent, now=now)
    assert h_dis.status == "disabled"
    assert h_dis.needs_repair is True

    # 8. update_launcher_language only updates matching project
    assert update_launcher_language("tr", project_root=other, launcher_dir=l_dir) is False
    assert update_launcher_language("tr", project_root=proj, launcher_dir=l_dir) is True
    assert json.loads(cfg.read_text(encoding="utf-8"))["language"] == "tr"


@pytest.mark.skipif(os.name != "nt", reason="Windows-only PowerShell launcher test")
def test_launcher_reports_missing_target_with_exit_2(tmp_path: Path):
    l_dir = tmp_path / "launcher"
    missing = tmp_path / "moved_away"
    ps1, _ = write_launcher_files(
        working_dir=missing,
        python_exe=missing / "pythonw.exe",
        script_path=missing / "app" / "run_backup.py",
        language="tr",
        launcher_dir=l_dir,
    )
    env = os.environ.copy()
    env["SAVEGUARD_NO_TOAST"] = "1"
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ps1),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=15,
    )
    assert proc.returncode == 2
    err_log = l_dir / LAUNCHER_ERROR_LOG_NAME
    assert err_log.exists()
    content = err_log.read_text(encoding="utf-8")
    assert "bulunamadı" in content


@pytest.mark.skipif(os.name != "nt", reason="Windows-only WScript silent launcher test")
def test_vbs_launcher_executes_silently_with_unicode_path_and_propagates_exit_2(tmp_path: Path):
    ws_exe = resolve_wscript_executable()
    if ws_exe is None:
        pytest.skip("wscript.exe not available")
    l_dir = tmp_path / "Çağrı_Şeyma_Özel"
    missing = tmp_path / "moved_away"
    write_launcher_files(
        working_dir=missing,
        python_exe=missing / "pythonw.exe",
        script_path=missing / "app" / "run_backup.py",
        language="tr",
        launcher_dir=l_dir,
    )
    vbs_path = get_launcher_vbs_path(l_dir)
    assert vbs_path.exists()

    env = os.environ.copy()
    env["SAVEGUARD_NO_TOAST"] = "1"
    proc = subprocess.run(
        [str(ws_exe), "//B", "//Nologo", str(vbs_path)],
        capture_output=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 2
    err_log = l_dir / LAUNCHER_ERROR_LOG_NAME
    assert err_log.exists()
    assert "bulunamadı" in err_log.read_text(encoding="utf-8")


def test_run_backup_global_crash_returns_3_and_toasts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    app_dir = str(Path(__file__).resolve().parent.parent)
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    import run_backup

    toasts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        run_backup.ConfigManager,
        "load",
        lambda self: (_ for _ in ()).throw(RuntimeError("config boom")),
    )
    monkeypatch.setattr(
        run_backup,
        "show_windows_toast",
        lambda title, msg, logger=None: toasts.append((title, msg)) or True,
    )
    monkeypatch.setattr(run_backup, "_record_fallback_crash", lambda exc: None)

    rc = run_backup.main(["--silent", "--notify", "--data-dir", str(tmp_path)])
    assert rc == 3
    assert len(toasts) == 1
    assert "config boom" in toasts[0][1]


@pytest.mark.skipif(os.name != "nt", reason="Windows-only Task Scheduler integration test")
def test_windows_task_scheduler_live_roundtrip(tmp_path: Path):
    test_task_name = "SaveGuard_Pytest_TempTask"
    l_dir = tmp_path / "Çağrı_Şeyma_Özel"
    try:
        ok, msg = install_task(
            delay_minutes=5,
            repeat_interval_hours=2,
            task_name=test_task_name,
            launcher_dir=l_dir,
        )
        assert ok is True, msg

        st = get_task_status(task_name=test_task_name)
        assert st.installed is True
        assert st.enabled is True
        assert st.delay_minutes == 5
        assert st.repeat_interval_hours == 2
        assert st.next_run_time is not None
        assert "Çağrı_Şeyma_Özel" in st.arguments
        if resolve_wscript_executable() is not None:
            assert "saveguard_launcher.vbs" in st.arguments
            assert "wscript.exe" in st.command.lower()
        else:
            assert "saveguard_launcher.ps1" in st.arguments

        health = evaluate_task_health(st)
        assert health.uses_launcher is True
        assert health.status in ("ok", "running")
        assert health.needs_repair is False
    finally:
        ok_del, _ = uninstall_task(task_name=test_task_name, launcher_dir=l_dir)
        assert ok_del is True

    st_after = get_task_status(task_name=test_task_name)
    assert st_after.installed is False

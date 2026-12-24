"""Tests for Windows Task Scheduler XML generation and live task registration."""

from __future__ import annotations

import os
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from src.scheduler import (
    build_task_xml,
    get_task_status,
    install_task,
    parse_iso_delay_minutes,
    uninstall_task,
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


@pytest.mark.skipif(os.name != "nt", reason="Windows-only Task Scheduler integration test")
def test_windows_task_scheduler_live_roundtrip():
    test_task_name = "SaveGuard_Pytest_TempTask"
    try:
        ok, msg = install_task(delay_minutes=5, repeat_interval_hours=2, task_name=test_task_name)
        assert ok is True, msg

        st = get_task_status(task_name=test_task_name)
        assert st.installed is True
        assert st.enabled is True
        assert st.delay_minutes == 5
        assert st.repeat_interval_hours == 2
        assert st.next_run_time is not None
        assert "run_backup.py" in st.arguments
    finally:
        ok_del, _ = uninstall_task(task_name=test_task_name)
        assert ok_del is True

    st_after = get_task_status(task_name=test_task_name)
    assert st_after.installed is False

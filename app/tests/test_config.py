"""Tests for configuration persistence, state tracking, and Windows folder sanitization."""

from __future__ import annotations

from pathlib import Path

from src.config import (
    BackupLock,
    BackupLockError,
    ConfigManager,
    StateStore,
    clear_log_file,
    export_portable_profile,
    format_bytes,
    import_portable_profile,
    sanitize_folder_name,
    setup_logger,
    win_long_path,
)
from src.models import AppConfig, GameEntry
from src.notifier import build_toast_ps_script


def test_default_config_values():
    cfg = AppConfig()
    assert cfg.backup_targets == [r"C:\GameSaveBackups", r"D:\GameSaveBackups"]
    assert cfg.keep_old_versions == 4
    assert cfg.max_versions == 5
    assert cfg.startup_delay_minutes == 5
    assert cfg.repeat_interval_hours == 2
    assert cfg.ignored_scan_paths == []
    assert cfg.language == "en"


def test_sanitize_folder_name():
    assert sanitize_folder_name("Baldur's Gate 3: Deluxe?") == "Baldur's Gate 3_ Deluxe_"
    assert sanitize_folder_name("  CON  ") == "CON_Game"
    assert sanitize_folder_name("NUL") == "NUL_Game"
    assert sanitize_folder_name("...") == "Game"
    assert sanitize_folder_name("Elden   Ring...") == "Elden Ring"


def test_format_bytes():
    assert format_bytes(512) == "512 B"
    assert format_bytes(2048) == "2.0 KB"
    assert format_bytes(5 * 1024 * 1024) == "5.0 MB"


def test_config_roundtrip(tmp_path: Path):
    mgr = ConfigManager(tmp_path)
    cfg = AppConfig(
        backup_targets=[str(tmp_path / "C_bak"), str(tmp_path / "D_bak")],
        keep_old_versions=4,
        startup_delay_minutes=7,
        ignored_scan_paths=[r"C:\Users\Test\Saved Games\Respawn\Apex"],
        games=[
            GameEntry(
                name="Elden Ring",
                source_paths=[r"C:\Fake\EldenRing"],
                exclude_patterns=["*.bak"],
                notes="Main char",
            )
        ],
    )
    mgr.save(cfg)

    loaded = mgr.load()
    assert loaded.backup_targets == cfg.backup_targets
    assert loaded.keep_old_versions == 4
    assert loaded.max_versions == 5
    assert loaded.startup_delay_minutes == 7
    assert loaded.ignored_scan_paths == [r"C:\Users\Test\Saved Games\Respawn\Apex"]
    assert len(loaded.games) == 1
    assert loaded.games[0].name == "Elden Ring"
    assert loaded.games[0].exclude_patterns == ["*.bak"]


def test_state_store_per_target(tmp_path: Path):
    store = StateStore(tmp_path)
    store.set_target_state(
        "g1",
        "Witcher 3",
        r"C:\Backups",
        content_hash="abc123",
        version_name="2026-12-24_10-00-00",
        version_path=r"C:\Backups\Witcher 3\2026-12-24_10-00-00",
        backed_up_at="2026-12-24T10:00:00",
        file_count=3,
        total_bytes=1024,
    )
    store.save()

    reloaded = StateStore(tmp_path)
    rec = reloaded.get_target_state("g1", r"c:\backups")
    assert rec is not None
    assert rec["last_hash"] == "abc123"
    assert reloaded.get_target_state("g1", r"D:\Backups") is None
    ts, sz, fc = reloaded.get_game_last_stats("g1")
    assert ts == "2026-12-24T10:00:00"
    assert sz == 1024
    assert fc == 3


def test_backup_lock_prevents_concurrent_acquisition(tmp_path: Path):
    lock1 = BackupLock(tmp_path)
    lock2 = BackupLock(tmp_path)
    with lock1:
        assert lock2.acquire() is False
        try:
            with lock2:
                raise AssertionError("Expected BackupLockError")
        except BackupLockError:
            pass
    # Once released, lock2 can acquire cleanly
    assert lock2.acquire() is True
    lock2.release()


def test_clear_log_file_leaves_no_null_bytes(tmp_path: Path):
    logger = setup_logger(tmp_path, name=f"test_logger_{tmp_path.name}")
    log_path = tmp_path / "saveguard.log"
    logger.info("ilk satir")
    clear_log_file(logger, log_path)
    assert log_path.read_bytes() == b""
    logger.info("ikinci satir")
    raw = log_path.read_bytes()
    assert b"\x00" not in raw
    assert b"ikinci satir" in raw
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


def test_win_long_path_prefix():
    short = r"C:\Games\Save\file.sav"
    assert not win_long_path(short).startswith("\\\\?\\")
    deep = "C:\\" + ("a" * 60 + "\\") * 5 + "save.sav"
    assert win_long_path(deep).startswith("\\\\?\\")


def test_toast_script_escapes_dollar_backtick_and_herestring():
    script = build_toast_ps_script("SaveGuard $100 `test` & <ok>\x00\x07", "Line1\x1b\n'@\nLine2")
    assert "$xml = @'" in script
    assert "SaveGuard $100 `test` &amp; &lt;ok&gt;" in script
    assert "\x00" not in script and "\x07" not in script and "\x1b" not in script
    assert "\n'@\nLine2" not in script


def test_portable_profile_export_and_cross_pc_import(tmp_path: Path):
    pc1_roots = {
        "%USERPROFILE%": tmp_path / "PC1" / "Users" / "Alice",
        "%DOCUMENTS%": tmp_path / "PC1" / "Users" / "Alice" / "Documents",
        "%SAVEDGAMES%": tmp_path / "PC1" / "Users" / "Alice" / "Saved Games",
        "%APPDATA%": tmp_path / "PC1" / "Users" / "Alice" / "AppData" / "Roaming",
        "%LOCALAPPDATA%": tmp_path / "PC1" / "Users" / "Alice" / "AppData" / "Local",
        "%LOCALLOW%": tmp_path / "PC1" / "Users" / "Alice" / "AppData" / "LocalLow",
        "%STEAM%": tmp_path / "PC1" / "Steam",
    }

    cfg1 = AppConfig(
        ignored_scan_paths=[str(pc1_roots["%SAVEDGAMES%"] / "Respawn" / "Apex")],
        games=[
            GameEntry(
                name="Elden Ring",
                source_paths=[str(pc1_roots["%APPDATA%"] / "EldenRing")],
            ),
            GameEntry(
                name="Hollow Knight",
                source_paths=[str(pc1_roots["%LOCALLOW%"] / "Team Cherry" / "Hollow Knight")],
            ),
            GameEntry(
                name="Terraria Steam",
                source_paths=[str(pc1_roots["%STEAM%"] / "userdata" / "11111" / "105600" / "remote")],
            ),
        ],
    )

    profile_file = tmp_path / "portable_profile.json"
    exported = export_portable_profile(cfg1, profile_file, roots_override=pc1_roots)
    assert exported["games"][0]["source_paths"] == [r"%APPDATA%\EldenRing"]
    assert exported["games"][1]["source_paths"] == [r"%LOCALLOW%\Team Cherry\Hollow Knight"]
    assert exported["games"][2]["source_paths"] == [r"%STEAM%\userdata\11111\105600\remote"]
    assert exported["ignored_scan_paths"] == [r"%SAVEDGAMES%\Respawn\Apex"]

    # Simulate PC2 with different username, OneDrive Documents, and single Steam account 22222 on E:\Steam
    pc2_steam = tmp_path / "PC2" / "E_Drive" / "Steam"
    (pc2_steam / "userdata" / "22222" / "105600" / "remote").mkdir(parents=True)
    pc2_roots = {
        "%USERPROFILE%": tmp_path / "PC2" / "Users" / "Bob",
        "%DOCUMENTS%": tmp_path / "PC2" / "Users" / "Bob" / "OneDrive" / "Documents",
        "%SAVEDGAMES%": tmp_path / "PC2" / "Users" / "Bob" / "Saved Games",
        "%APPDATA%": tmp_path / "PC2" / "Users" / "Bob" / "AppData" / "Roaming",
        "%LOCALAPPDATA%": tmp_path / "PC2" / "Users" / "Bob" / "AppData" / "Local",
        "%LOCALLOW%": tmp_path / "PC2" / "Users" / "Bob" / "AppData" / "LocalLow",
        "%STEAM%": pc2_steam,
    }

    cfg2 = AppConfig(backup_targets=[str(tmp_path / "PC2" / "Backups")])
    added_games, added_ignored = import_portable_profile(
        cfg2,
        profile_file,
        merge=True,
        roots_override=pc2_roots,
    )
    assert added_games == 3
    assert added_ignored == 1
    assert cfg2.games[0].source_paths == [str(pc2_roots["%APPDATA%"] / "EldenRing")]
    assert cfg2.games[1].source_paths == [str(pc2_roots["%LOCALLOW%"] / "Team Cherry" / "Hollow Knight")]
    assert cfg2.games[2].source_paths == [str(pc2_steam / "userdata" / "22222" / "105600" / "remote")]
    assert cfg2.ignored_scan_paths == [str(pc2_roots["%SAVEDGAMES%"] / "Respawn" / "Apex")]


def test_corrupt_config_and_state_are_preserved(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{broken json", encoding="utf-8")
    mgr = ConfigManager(tmp_path)
    loaded_cfg = mgr.load()
    assert loaded_cfg.games == []
    assert mgr.last_corrupt_backup is not None
    assert mgr.last_corrupt_backup.exists()
    assert mgr.last_corrupt_backup.read_text(encoding="utf-8") == "{broken json"

    state_path = tmp_path / "state.json"
    state_path.write_text("[not an object]", encoding="utf-8")
    store = StateStore(tmp_path)
    assert store.last_corrupt_backup is not None
    assert store.last_corrupt_backup.exists()
    assert store.last_corrupt_backup.read_text(encoding="utf-8") == "[not an object]"


def test_sync_target_state_after_delete_clears_stat_sig_even_with_replacement(tmp_path: Path):
    store = StateStore(tmp_path)
    store.set_target_state(
        "g1",
        "Game",
        r"C:\Backups",
        content_hash="hash_new",
        version_name="v2",
        version_path=r"C:\Backups\Game\v2",
        backed_up_at="2026-12-25T10:00:00",
        file_count=1,
        total_bytes=10,
        stat_signature="sig_v2",
    )
    assert store.get_cached_digest("g1", "sig_v2") == "hash_new"

    store.sync_target_state_after_delete(
        "g1",
        r"C:\Backups",
        r"C:\Backups\Game\v2",
        replacement={
            "target_root": r"C:\Backups",
            "last_hash": "hash_old",
            "last_version_name": "v1",
            "last_version_path": r"C:\Backups\Game\v1",
            "last_backup_at": "2026-12-24T10:00:00",
            "file_count": 1,
            "total_bytes": 10,
        },
    )
    assert store.get_cached_digest("g1", "sig_v2") is None
    assert store.get_target_state("g1", r"C:\Backups")["last_version_name"] == "v1"


def test_win_walk_root_and_atomic_write_retry(tmp_path: Path, monkeypatch):
    import os
    from src import config as cfg_mod

    short_dir = str(tmp_path / "short")
    if os.name == "nt":
        assert cfg_mod.win_walk_root(short_dir).startswith("\\\\?\\")

    target_json = tmp_path / "retry_test.json"
    real_replace = os.replace
    attempts = {"n": 0}

    def _flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PermissionError("simulated AV lock")
        return real_replace(src, dst)

    monkeypatch.setattr(cfg_mod.os, "replace", _flaky_replace)
    cfg_mod.atomic_write_json(target_json, {"ok": True})
    assert attempts["n"] == 2
    assert target_json.exists()

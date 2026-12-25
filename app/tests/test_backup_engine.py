"""Tests for BackupEngine: copy-only, dual targets, 3-version retention, per-target recovery, and restore."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from src.backup_engine import BackupEngine, META_FILENAME, paths_overlap
from src.config import ConfigManager, StateStore
from src.models import AppConfig, GameEntry
import run_backup


def _make_engine(tmp_path: Path, keep_old_versions: int = 4) -> tuple[AppConfig, StateStore, BackupEngine, Path, Path]:
    target_c = tmp_path / "C_Target"
    target_d = tmp_path / "D_Target"
    data_dir = tmp_path / "data"
    cfg = AppConfig(
        backup_targets=[str(target_c), str(target_d)],
        keep_old_versions=keep_old_versions,
        min_free_space_mb=0,
        show_notifications=False,
    )
    state = StateStore(data_dir)
    engine = BackupEngine(cfg, state, retry_delay=0.0)
    return cfg, state, engine, target_c, target_d


def test_copy_only_dual_target_and_unchanged_skip(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)

    src_dir = tmp_path / "Orig" / "EldenRing"
    src_dir.mkdir(parents=True)
    save_file = src_dir / "ER0000.sl2"
    save_file.write_bytes(b"version_1_data")

    game = GameEntry(name="Elden Ring", source_paths=[str(src_dir)])
    cfg.games.append(game)

    # First backup: copies to BOTH targets
    res1 = engine.backup_game(game)
    assert res1.any_backed_up is True
    assert res1.any_error is False
    assert all(o.status == "backed_up" for o in res1.outcomes)

    # Source must remain completely intact (copy, NOT move)
    assert save_file.exists()
    assert save_file.read_bytes() == b"version_1_data"

    # Verify folder hierarchy: <Target>/<GameName>/<Version>/<OrigDirName>/ER0000.sl2
    for target in (target_c, target_d):
        game_root = target / "Elden Ring"
        ver_dirs = [p for p in game_root.iterdir() if p.is_dir()]
        assert len(ver_dirs) == 1
        copied = ver_dirs[0] / "EldenRing" / "ER0000.sl2"
        assert copied.exists()
        assert copied.read_bytes() == b"version_1_data"
        assert (ver_dirs[0] / META_FILENAME).exists()

    # Second run without changes: skipped on BOTH targets, no duplicate version created
    res2 = engine.backup_game(game)
    assert res2.all_unchanged is True
    for target in (target_c, target_d):
        ver_dirs = [p for p in (target / "Elden Ring").iterdir() if p.is_dir()]
        assert len(ver_dirs) == 1


def test_keeps_five_versions_by_default_and_prunes_readonly(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path, keep_old_versions=4)

    src_dir = tmp_path / "Orig" / "WitcherSaves"
    src_dir.mkdir(parents=True)
    save_file = src_dir / "ManualSave.sav"

    game = GameEntry(name="The Witcher 3", source_paths=[str(src_dir)])
    cfg.games.append(game)

    # Create 7 distinct save states
    for i in range(1, 8):
        if save_file.exists():
            os.chmod(save_file, stat.S_IWRITE)
        save_file.write_bytes(f"save_payload_v{i}".encode("utf-8"))
        # Mark v1 read-only to test safe pruning of read-only files on Windows
        if i == 1:
            os.chmod(save_file, stat.S_IREAD)
        res = engine.backup_game(game)
        assert all(o.status == "backed_up" for o in res.outcomes)

    # Ensure source is still writable for cleanup
    os.chmod(save_file, stat.S_IWRITE)

    # Exactly 5 newest versions (v3..v7) must remain on BOTH C and D
    for target in (target_c, target_d):
        game_root = target / "The Witcher 3"
        ver_dirs = sorted([p for p in game_root.iterdir() if p.is_dir()], key=lambda p: p.name)
        assert len(ver_dirs) == 5
        payloads = [(vd / "WitcherSaves" / "ManualSave.sav").read_bytes() for vd in ver_dirs]
        assert payloads == [
            b"save_payload_v3",
            b"save_payload_v4",
            b"save_payload_v5",
            b"save_payload_v6",
            b"save_payload_v7",
        ]


def test_per_target_recovery_when_one_target_missing_or_deleted(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)

    src_dir = tmp_path / "Orig" / "Hades"
    src_dir.mkdir(parents=True)
    (src_dir / "Profile1.sav").write_bytes(b"zagreus_run_1")

    game = GameEntry(name="Hades", source_paths=[str(src_dir)])
    cfg.games.append(game)

    # Initial backup to both
    res1 = engine.backup_game(game)
    assert all(o.status == "backed_up" for o in res1.outcomes)

    # Simulate D: backup folder accidentally deleted while C: remains intact
    d_ver_path = Path(res1.outcomes[1].version_path)
    for p in sorted(d_ver_path.rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    d_ver_path.rmdir()

    # Re-run WITHOUT source changes: C: should be unchanged, D: should automatically re-copy!
    res2 = engine.backup_game(game)
    by_target = {o.target_root: o.status for o in res2.outcomes}
    assert by_target[str(target_c)] == "unchanged"
    assert by_target[str(target_d)] == "backed_up"


def test_multiple_sources_colliding_names_and_safe_restore(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)

    src_a = tmp_path / "SlotA" / "saves"
    src_b = tmp_path / "SlotB" / "saves"
    src_a.mkdir(parents=True)
    src_b.mkdir(parents=True)
    (src_a / "a.sav").write_bytes(b"A_v1")
    (src_b / "b.sav").write_bytes(b"B_v1")

    game = GameEntry(name="DualPathGame", source_paths=[str(src_a), str(src_b)])
    cfg.games.append(game)

    res1 = engine.backup_game(game)
    assert all(o.status == "backed_up" for o in res1.outcomes)

    # Mutate saves to v2 and back up again
    (src_a / "a.sav").write_bytes(b"A_v2_corrupted")
    (src_b / "b.sav").write_bytes(b"B_v2_corrupted")
    engine.backup_game(game)

    # List versions and pick the older v1 version on target_c
    versions = [v for v in engine.list_versions(game) if v.target_root == str(target_c)]
    assert len(versions) == 2
    oldest_v1 = versions[-1]

    restore_res = engine.restore_version(oldest_v1, create_safety_backup=True)
    assert restore_res.success is True
    assert restore_res.restored_files == 2
    assert restore_res.safety_backup_path is not None

    # Original save paths now contain v1 again
    assert (src_a / "a.sav").read_bytes() == b"A_v1"
    assert (src_b / "b.sav").read_bytes() == b"B_v1"

    # Pre-restore safety snapshot preserved the v2 state before overwriting
    safety_dir = Path(restore_res.safety_backup_path)
    assert (safety_dir / "saves" / "a.sav").read_bytes() == b"A_v2_corrupted"
    assert (safety_dir / "saves_2" / "b.sav").read_bytes() == b"B_v2_corrupted"


def test_cli_runner_end_to_end(tmp_path: Path):
    data_dir = tmp_path / "app_data"
    src_dir = tmp_path / "SaveSrc" / "Balatro"
    src_dir.mkdir(parents=True)
    (src_dir / "profile.jkr").write_bytes(b"joker_deck")

    target_c = tmp_path / "C_Out"
    target_d = tmp_path / "D_Out"

    mgr = ConfigManager(data_dir)
    mgr.save(
        AppConfig(
            backup_targets=[str(target_c), str(target_d)],
            keep_old_versions=2,
            show_notifications=False,
            games=[GameEntry(name="Balatro", source_paths=[str(src_dir)])],
        )
    )

    rc = run_backup.main(["--silent", "--data-dir", str(data_dir)])
    assert rc == 0
    assert (target_c / "Balatro").exists()
    assert (target_d / "Balatro").exists()


def test_rename_game_backups_migrates_folders_and_state(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)
    src_dir = tmp_path / "Orig" / "SaveGames"
    src_dir.mkdir(parents=True)
    (src_dir / "slot0.sav").write_bytes(b"stellar_data")

    game = GameEntry(name="SB", source_paths=[str(src_dir)])
    cfg.games.append(game)
    res1 = engine.backup_game(game)
    assert all(o.status == "backed_up" for o in res1.outcomes)

    # Rename SB -> Stellar Blade
    game.name = "Stellar Blade"
    ok, _ = engine.rename_game_backups(game.id, "SB", "Stellar Blade")
    assert ok is True
    assert not (target_c / "SB").exists()
    assert (target_c / "Stellar Blade").exists()
    assert (target_d / "Stellar Blade").exists()

    # Versions are still visible under the new name and unchanged check still succeeds
    assert len(engine.list_versions(game)) == 2
    res2 = engine.backup_game(game)
    assert res2.all_unchanged is True


def test_paths_overlap_blocks_nested_target(tmp_path: Path):
    src_dir = tmp_path / "MyGames"
    nested_target = src_dir / "Backups"
    src_dir.mkdir()
    (src_dir / "s1.sav").write_bytes(b"data")

    assert paths_overlap(src_dir, nested_target) is True
    assert paths_overlap(nested_target, src_dir) is True

    cfg = AppConfig(
        backup_targets=[str(nested_target)],
        min_free_space_mb=0,
        show_notifications=False,
    )
    game = GameEntry(name="NestedGame", source_paths=[str(src_dir)])
    cfg.games.append(game)
    engine = BackupEngine(cfg, StateStore(tmp_path / "data"), retry_delay=0.0)
    res = engine.backup_game(game)
    assert res.any_error is True
    assert "nested" in res.outcomes[0].message.lower() or "iç içe" in res.outcomes[0].message.lower()


def test_low_disk_space_guard_aborts_before_copying(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)
    cfg.min_free_space_mb = 999_999_999  # Impossibly high free space threshold (~1 PB)

    src_dir = tmp_path / "Orig" / "TinySave"
    src_dir.mkdir(parents=True)
    (src_dir / "a.sav").write_bytes(b"abc")
    game = GameEntry(name="TinyGame", source_paths=[str(src_dir)])
    cfg.games.append(game)

    res = engine.backup_game(game)
    assert res.any_error is True
    assert all(
        ("free space" in o.message.lower() or "boş alan" in o.message.lower())
        for o in res.outcomes
    )
    assert not (target_c / "TinyGame").exists()


def test_clean_restore_removes_corrupted_extra_files_and_unique_safety_dirs(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)
    src_dir = tmp_path / "Orig" / "WorldSave"
    src_dir.mkdir(parents=True)
    (src_dir / "level.dat").write_bytes(b"clean_v1")

    game = GameEntry(name="MinecraftTest", source_paths=[str(src_dir)])
    cfg.games.append(game)
    engine.backup_game(game)

    # Simulate game later creating an extra corrupted file
    (src_dir / "level.dat").write_bytes(b"broken_v2")
    (src_dir / "corrupt_extra.tmp2").write_bytes(b"junk")

    ver_c = [v for v in engine.list_versions(game) if v.target_root == str(target_c)][0]
    r1 = engine.restore_version(ver_c, create_safety_backup=True, clean_restore=True)
    assert r1.success is True
    assert (src_dir / "level.dat").read_bytes() == b"clean_v1"
    assert not (src_dir / "corrupt_extra.tmp2").exists()
    assert r1.safety_backup_path is not None
    assert (Path(r1.safety_backup_path) / "WorldSave" / "corrupt_extra.tmp2").exists()

    # Restoring a second time within the same second creates a distinct safety dir
    r2 = engine.restore_version(ver_c, create_safety_backup=True, clean_restore=False)
    assert r2.success is True
    assert r2.safety_backup_path != r1.safety_backup_path

    # Usage helper reports non-zero bytes on both targets
    usage = engine.get_total_backup_usage()
    assert usage[str(target_c)] > 0
    assert usage[str(target_d)] > 0


def test_restore_respects_backup_lock(tmp_path: Path):
    from src.config import BackupLock

    cfg, state, engine, target_c, _ = _make_engine(tmp_path)
    src_dir = tmp_path / "Orig" / "LockedGame"
    src_dir.mkdir(parents=True)
    (src_dir / "save.dat").write_bytes(b"v1")

    game = GameEntry(name="LockedGame", source_paths=[str(src_dir)])
    cfg.games.append(game)
    engine.backup_game(game)
    ver = [v for v in engine.list_versions(game) if v.target_root == str(target_c)][0]

    with BackupLock(state.data_dir):
        res = engine.restore_version(ver)
        assert res.success is False
        assert "running" in res.message.lower() or "çalışıyor" in res.message.lower()


def test_fast_stat_precheck_skips_file_reads_when_unchanged(tmp_path: Path, monkeypatch):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)
    src_dir = tmp_path / "Orig" / "Cyberpunk"
    src_dir.mkdir(parents=True)
    save_f = src_dir / "autosave.dat"
    save_f.write_bytes(b"big_payload_v1" * 100)

    game = GameEntry(name="Cyberpunk 2077", source_paths=[str(src_dir)])
    cfg.games.append(game)

    res1 = engine.backup_game(game)
    assert res1.any_backed_up is True

    # Block opening the save file to prove the 2nd check uses stat_signature without reading bytes
    real_open = open

    def guard_open(file, mode="r", *args, **kwargs):
        if "autosave.dat" in str(file) and "b" in mode:
            raise AssertionError("Save file bytes should not be read when stat_signature matches!")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", guard_open)
    res2 = engine.backup_game(game, force=False)
    assert res2.all_unchanged is True
    assert res2.content_hash == res1.content_hash


def test_ntfs_hardlink_deduplication_and_physical_usage(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)
    cfg.use_hardlinks = True

    src_dir = tmp_path / "Orig" / "BigRPG"
    src_dir.mkdir(parents=True)
    unchanged_blob = src_dir / "world_static.bin"
    active_slot = src_dir / "slot_latest.sav"
    unchanged_blob.write_bytes(b"U" * 65536)
    active_slot.write_bytes(b"slot_v1")

    game = GameEntry(name="BigRPG", source_paths=[str(src_dir)])
    cfg.games.append(game)

    res1 = engine.backup_game(game)
    assert all(o.status == "backed_up" for o in res1.outcomes)

    # Modify ONLY active_slot; world_static.bin stays identical
    active_slot.write_bytes(b"slot_v2_updated")
    res2 = engine.backup_game(game)
    assert all(o.status == "backed_up" for o in res2.outcomes)
    assert all(o.hardlinked_count == 1 for o in res2.outcomes)

    v1_blob = Path(res1.outcomes[0].version_path) / "BigRPG" / "world_static.bin"
    v2_blob = Path(res2.outcomes[0].version_path) / "BigRPG" / "world_static.bin"
    st1 = os.stat(v1_blob)
    st2 = os.stat(v2_blob)
    if st1.st_ino and st2.st_ino:
        assert st1.st_ino == st2.st_ino
        assert st2.st_nlink >= 2

    # Physical usage must NOT double-count the 64 KB hardlinked world_static.bin
    usage_c = engine.get_total_backup_usage()[str(target_c)]
    assert usage_c < (65536 * 2)


def test_pinned_version_survives_pruning_and_syncs_notes(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path, keep_old_versions=2)  # max_versions = 3
    src_dir = tmp_path / "Orig" / "BossGame"
    src_dir.mkdir(parents=True)
    save_f = src_dir / "hero.sav"

    game = GameEntry(name="BossGame", source_paths=[str(src_dir)])
    cfg.games.append(game)

    save_f.write_bytes(b"before_final_boss")
    r1 = engine.backup_game(game)
    v1_c_path = r1.outcomes[0].version_path
    assert v1_c_path is not None

    # Pin v1 and attach milestone note across both C: and D:
    updated_dirs = engine.update_version_metadata(
        v1_c_path,
        pinned=True,
        note="Before Final Boss",
        sync_across_targets=True,
        game_name=game.name,
    )
    assert len(updated_dirs) == 2

    # Create 5 newer unpinned backups -> rolling window keeps 3 unpinned + 1 pinned = 4 total
    for idx in range(2, 7):
        save_f.write_bytes(f"after_boss_{idx}".encode("utf-8"))
        engine.backup_game(game)

    details = engine.count_versions_detail_per_target(game)
    assert details[str(target_c)] == (4, 1)
    assert details[str(target_d)] == (4, 1)

    c_versions = [v for v in engine.list_versions(game) if v.target_root == str(target_c)]
    pinned_vers = [v for v in c_versions if v.pinned]
    assert len(pinned_vers) == 1
    assert pinned_vers[0].note == "Before Final Boss"
    assert (Path(pinned_vers[0].version_path) / "BossGame" / "hero.sav").read_bytes() == b"before_final_boss"


def test_version_change_diffs_and_safe_single_version_delete(tmp_path: Path):
    cfg, state, engine, target_c, target_d = _make_engine(tmp_path)
    src_dir = tmp_path / "Orig" / "DiffGame"
    src_dir.mkdir(parents=True)
    (src_dir / "a.sav").write_bytes(b"a_v1")
    (src_dir / "b.sav").write_bytes(b"b_static")

    game = GameEntry(name="DiffGame", source_paths=[str(src_dir)])
    cfg.games.append(game)

    # v1: initial
    engine.backup_game(game)
    # v2: modify a.sav, add c.sav, keep b.sav unchanged
    (src_dir / "a.sav").write_bytes(b"a_v2_modified")
    (src_dir / "c.sav").write_bytes(b"c_new")
    engine.backup_game(game)
    # v3: remove b.sav
    (src_dir / "b.sav").unlink()
    engine.backup_game(game)

    c_vers = [v for v in engine.list_versions(game, include_diffs=True) if v.target_root == str(target_c)]
    assert len(c_vers) == 3
    v3, v2, v1 = c_vers[0], c_vers[1], c_vers[2]

    assert v1.is_initial is True
    assert v2.added_files == ["c.sav"]
    assert v2.modified_files == ["a.sav"]
    assert v2.removed_files == []
    assert v2.unchanged_count == 1
    assert v3.removed_files == ["b.sav"]
    assert v3.unchanged_count == 2

    # Pin v1 -> deleting pinned version must be blocked
    engine.update_version_metadata(v1.version_path, pinned=True, sync_across_targets=True, game_name=game.name)
    ok_pin_del, _, _ = engine.delete_version(v1, game_id=game.id, sync_across_targets=True)
    assert ok_pin_del is False

    # Delete v3 across both C: and D: -> state falls back cleanly to v2 and remaining versions stay intact
    assert engine.has_sibling_version(v3) is True
    ok_del, cnt_del, _ = engine.delete_version(v3, game_id=game.id, sync_across_targets=True)
    assert ok_del is True
    assert cnt_del == 2
    assert len([v for v in engine.list_versions(game) if v.target_root == str(target_c)]) == 2
    assert len([v for v in engine.list_versions(game) if v.target_root == str(target_d)]) == 2
    assert state.get_target_state(game.id, str(target_c))["last_version_name"] == v2.version_name
    assert (Path(v2.version_path) / "DiffGame" / "b.sav").read_bytes() == b"b_static"


def test_portable_restore_adapts_modern_and_legacy_paths_for_new_pc(tmp_path: Path):
    import json

    cfg, state, engine, target_c, _ = _make_engine(tmp_path)
    src_dir = tmp_path / "OldPC" / "Users" / "Alice" / "AppData" / "Roaming" / "EldenRing"
    src_dir.mkdir(parents=True)
    (src_dir / "ER0000.sl2").write_bytes(b"alice_tarnished_save")

    game = GameEntry(name="Elden Ring", source_paths=[str(src_dir)])
    cfg.games.append(game)
    res = engine.backup_game(game)
    assert res.any_backed_up is True

    # Rewrite backup meta to simulate a modern portable backup from Alice -> restoring on Bob's PC
    ver = [v for v in engine.list_versions(game) if v.target_root == str(target_c)][0]
    meta_path = Path(ver.version_path) / META_FILENAME
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["source_mappings"][0]["source"] = r"C:\Users\Alice\AppData\Roaming\EldenRing"
    meta["source_mappings"][0]["portable_source"] = r"%APPDATA%\EldenRing"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    bob_roots = {
        "%USERPROFILE%": tmp_path / "NewPC" / "Users" / "Bob",
        "%DOCUMENTS%": tmp_path / "NewPC" / "Users" / "Bob" / "OneDrive" / "Documents",
        "%SAVEDGAMES%": tmp_path / "NewPC" / "Users" / "Bob" / "Saved Games",
        "%APPDATA%": tmp_path / "NewPC" / "Users" / "Bob" / "AppData" / "Roaming",
        "%LOCALAPPDATA%": tmp_path / "NewPC" / "Users" / "Bob" / "AppData" / "Local",
        "%LOCALLOW%": tmp_path / "NewPC" / "Users" / "Bob" / "AppData" / "LocalLow",
    }

    ver_modern = [v for v in engine.list_versions(game) if v.target_root == str(target_c)][0]
    r_modern = engine.restore_version(
        ver_modern,
        create_safety_backup=False,
        adapt_paths=True,
        roots_override=bob_roots,
    )
    assert r_modern.success is True
    bob_elden = bob_roots["%APPDATA%"] / "EldenRing" / "ER0000.sl2"
    assert bob_elden.exists()
    assert bob_elden.read_bytes() == b"alice_tarnished_save"

    # Also test LEGACY backup (no portable_source key, only C:\Users\Alice\Documents\My Games\Terraria)
    meta["source_mappings"][0] = {
        "source": r"C:\Users\Alice\Documents\My Games\Terraria",
        "subdir": "EldenRing",
        "is_file": False,
    }
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    ver_legacy = [v for v in engine.list_versions(game) if v.target_root == str(target_c)][0]
    r_legacy = engine.restore_version(
        ver_legacy,
        create_safety_backup=False,
        adapt_paths=True,
        roots_override=bob_roots,
    )
    assert r_legacy.success is True
    bob_terraria = bob_roots["%DOCUMENTS%"] / "My Games" / "Terraria" / "ER0000.sl2"
    assert bob_terraria.exists()
    assert bob_terraria.read_bytes() == b"alice_tarnished_save"


def test_restore_rejects_missing_backup_subdir_without_wiping_live(tmp_path: Path):
    src = tmp_path / "SaveDir"
    src.mkdir()
    live_file = src / "save.sav"
    live_file.write_bytes(b"live_data")

    target = tmp_path / "Backups"
    cfg = AppConfig(backup_targets=[str(target)])
    game = GameEntry(name="SafeGame", source_paths=[str(src)])
    cfg.games.append(game)

    state = StateStore(tmp_path / "data")
    engine = BackupEngine(cfg, state, retry_delay=0.0)
    engine.backup_all()

    ver = engine.list_versions(game)[0]
    # Simulate corrupted/missing backup subfolder
    import shutil
    shutil.rmtree(Path(ver.version_path) / "SaveDir")

    res = engine.restore_version(ver, clean_restore=True, create_safety_backup=False)
    assert res.success is False
    assert live_file.exists()
    assert live_file.read_bytes() == b"live_data"


def test_update_version_metadata_respects_backup_lock(tmp_path: Path):
    from src.config import BackupLock, BackupLockError
    import pytest

    src = tmp_path / "SaveDir"
    src.mkdir()
    (src / "save.sav").write_bytes(b"data")

    target = tmp_path / "Backups"
    cfg = AppConfig(backup_targets=[str(target)])
    game = GameEntry(name="LockGame", source_paths=[str(src)])
    cfg.games.append(game)

    data_dir = tmp_path / "data"
    state = StateStore(data_dir)
    engine = BackupEngine(cfg, state, retry_delay=0.0)
    engine.backup_all()
    ver = engine.list_versions(game)[0]

    with BackupLock(data_dir):
        with pytest.raises(BackupLockError):
            engine.update_version_metadata(ver.version_path, pinned=True)


def test_backup_all_skips_per_game_state_writes_when_unchanged(tmp_path: Path, monkeypatch):
    src1 = tmp_path / "G1"
    src2 = tmp_path / "G2"
    src1.mkdir()
    src2.mkdir()
    (src1 / "a.sav").write_bytes(b"111")
    (src2 / "b.sav").write_bytes(b"222")

    target = tmp_path / "Backups"
    cfg = AppConfig(backup_targets=[str(target)])
    cfg.games = [
        GameEntry(name="G1", source_paths=[str(src1)]),
        GameEntry(name="G2", source_paths=[str(src2)]),
    ]
    state = StateStore(tmp_path / "data")
    engine = BackupEngine(cfg, state, retry_delay=0.0)
    engine.backup_all()

    save_calls = 0
    orig_save = state.save

    def _counting_save():
        nonlocal save_calls
        save_calls += 1
        orig_save()

    monkeypatch.setattr(state, "save", _counting_save)
    # Force fallback past stat precheck without changing content -> still unchanged, only 1 save at end of backup_all
    engine.backup_all()
    assert save_calls == 1


def test_paths_overlap_expands_env_vars(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SG_TEST_ROOT", str(tmp_path))
    assert paths_overlap(r"%SG_TEST_ROOT%\Games\Save", str(tmp_path / "Games")) is True
    assert paths_overlap(r"%SG_TEST_ROOT%\Games", str(tmp_path / "Other")) is False


def test_rename_game_backups_respects_backup_lock(tmp_path: Path):
    from src.config import BackupLock

    src = tmp_path / "SaveDir"
    src.mkdir()
    (src / "save.sav").write_bytes(b"data")
    target = tmp_path / "Backups"
    cfg = AppConfig(backup_targets=[str(target)])
    game = GameEntry(name="OldName", source_paths=[str(src)])
    cfg.games.append(game)

    data_dir = tmp_path / "data"
    state = StateStore(data_dir)
    engine = BackupEngine(cfg, state, retry_delay=0.0)
    engine.backup_all()

    with BackupLock(data_dir):
        ok, msg = engine.rename_game_backups(game.id, "OldName", "NewName")
        assert ok is False
        assert msg


def test_deep_nested_long_path_backup_and_restore(tmp_path: Path):
    import os
    from src.config import win_long_path
    if os.name != "nt":
        return
    src = tmp_path / "S"
    deep = src / ("d" * 70) / ("e" * 70) / ("f" * 70) / ("g" * 70)
    os.makedirs(win_long_path(deep), exist_ok=True)
    deep_file = deep / "deep.sav"
    with open(win_long_path(deep_file), "wb") as fh:
        fh.write(b"deep_payload")

    target = tmp_path / "B"
    cfg = AppConfig(backup_targets=[str(target)])
    game = GameEntry(name="DeepGame", source_paths=[str(src)])
    cfg.games.append(game)

    state = StateStore(tmp_path / "data")
    engine = BackupEngine(cfg, state, retry_delay=0.0)
    res_bk = engine.backup_all()
    assert res_bk[0].any_backed_up is True
    assert res_bk[0].file_count == 1

    os.unlink(win_long_path(deep_file))
    ver = engine.list_versions(game)[0]
    res_rt = engine.restore_version(ver, clean_restore=True, create_safety_backup=False)
    assert res_rt.success is True
    assert res_rt.restored_files == 1
    with open(win_long_path(deep_file), "rb") as fh:
        assert fh.read() == b"deep_payload"


def test_rename_game_backups_prevents_split_brain_on_conflict_and_rolls_back(tmp_path: Path, monkeypatch):
    from src import backup_engine as be

    src = tmp_path / "SaveDir"
    src.mkdir()
    (src / "save.sav").write_bytes(b"data")

    target_c = tmp_path / "C_Bak"
    target_d = tmp_path / "D_Bak"
    cfg = AppConfig(backup_targets=[str(target_c), str(target_d)])
    game = GameEntry(name="OldGame", source_paths=[str(src)])
    cfg.games.append(game)

    state = StateStore(tmp_path / "data")
    engine = BackupEngine(cfg, state, retry_delay=0.0)
    engine.backup_all()

    # 1. Conflict on D: aborts BEFORE moving C:
    (target_d / "NewGame").mkdir()
    ok, msg = engine.rename_game_backups(game.id, "OldGame", "NewGame")
    assert ok is False
    assert (target_c / "OldGame").exists()
    assert not (target_c / "NewGame").exists()

    # Remove conflict and test mid-move OSError rollback on second drive
    (target_d / "NewGame").rmdir()
    real_rename = be._rename_dir_with_retry
    calls = {"n": 0}

    def _fail_second(s: Path, d: Path, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated lock on D:")
        return real_rename(s, d, **kw)

    monkeypatch.setattr(be, "_rename_dir_with_retry", _fail_second)
    ok2, msg2 = engine.rename_game_backups(game.id, "OldGame", "NewGame")
    assert ok2 is False
    # C: must have been rolled back to OldGame
    assert (target_c / "OldGame").exists()
    assert not (target_c / "NewGame").exists()
    assert (target_d / "OldGame").exists()

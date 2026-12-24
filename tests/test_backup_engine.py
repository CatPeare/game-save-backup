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

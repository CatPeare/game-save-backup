"""Tests for deterministic SHA-256 hashing and exclusion filtering."""

from __future__ import annotations

from pathlib import Path

from src.hasher import compute_snapshot_digest, scan_sources, should_exclude


def test_should_exclude_patterns():
    patterns = ["*.tmp", "*.log", "Cache", "ShaderCache"]
    assert should_exclude(Path("save.tmp"), patterns) is True
    assert should_exclude(Path("debug.LOG"), patterns) is True
    assert should_exclude(Path("Cache/data.bin"), patterns) is True
    assert should_exclude(Path("sub/shadercache/file.dat"), patterns) is True
    assert should_exclude(Path("slot01.sav"), patterns) is False


def test_hash_stability_and_change_detection(tmp_path: Path):
    save_dir = tmp_path / "GameSaves"
    save_dir.mkdir()
    (save_dir / "slot1.sav").write_bytes(b"level=10;gold=500")
    (save_dir / "debug.log").write_text("ignored log", encoding="utf-8")
    (save_dir / "Cache").mkdir()
    (save_dir / "Cache" / "temp.bin").write_bytes(b"0000")

    snap1 = scan_sources([str(save_dir)], exclude_patterns=["*.log", "Cache"])
    snap2 = scan_sources([str(save_dir)], exclude_patterns=["*.log", "Cache"])
    assert snap1.digest == snap2.digest
    assert snap1.file_count == 1

    # Modifying an excluded file must NOT change the digest
    (save_dir / "debug.log").write_text("new log content", encoding="utf-8")
    snap3 = scan_sources([str(save_dir)], exclude_patterns=["*.log", "Cache"])
    assert snap3.digest == snap1.digest

    # Modifying an actual save file MUST change the digest
    (save_dir / "slot1.sav").write_bytes(b"level=11;gold=750")
    snap4 = scan_sources([str(save_dir)], exclude_patterns=["*.log", "Cache"])
    assert snap4.digest != snap1.digest


def test_single_file_source(tmp_path: Path):
    save_file = tmp_path / "profile.sav"
    save_file.write_bytes(b"hero_data")
    snap = scan_sources([str(save_file)])
    assert snap.file_count == 1
    assert snap.total_bytes == len(b"hero_data")
    assert snap.missing_sources == []


def test_locked_file_retries_once_then_succeeds(tmp_path: Path, monkeypatch):
    save_file = tmp_path / "locked.sav"
    save_file.write_bytes(b"important_save")

    real_open = open
    attempts = {"count": 0}

    def flaky_open(file, mode="r", *args, **kwargs):
        if str(file).endswith("locked.sav") and "rb" in mode:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise PermissionError("Temporarily locked by game")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", flaky_open)
    snap = scan_sources([str(save_file)], retry_delay=0.01)
    assert attempts["count"] == 2
    assert snap.file_count == 1


def test_stat_signature_and_deferred_digest_zero_reads(tmp_path: Path, monkeypatch):
    save_dir = tmp_path / "FastCheckSaves"
    save_dir.mkdir()
    f1 = save_dir / "slot1.sav"
    f1.write_bytes(b"payload_alpha")

    full_snap = scan_sources([str(save_dir)], compute_hash=True)
    assert full_snap.digest
    assert full_snap.stat_signature
    assert full_snap.files[0].file_hash

    # Verify compute_hash=False does NOT open any file for reading
    def forbid_open(*args, **kwargs):
        raise AssertionError("open() should not be called during stat-only scan")

    monkeypatch.setattr("builtins.open", forbid_open)
    fast_snap = scan_sources([str(save_dir)], compute_hash=False)
    assert fast_snap.digest == ""
    assert fast_snap.stat_signature == full_snap.stat_signature

    monkeypatch.undo()
    computed = compute_snapshot_digest(fast_snap)
    assert computed == full_snap.digest
    assert fast_snap.files[0].file_hash == full_snap.files[0].file_hash

"""Core game save backup, version retention, hardlink deduplication, pinning, and restore engine.

Guarantees:
- COPY ONLY: Source save files are never moved or deleted during backup.
- FAST STAT PRE-CHECK: Skips unchanged games in <1 ms via (path, size, mtime_ns) signature before SHA-256.
- NTFS HARDLINK DEDUPLICATION: Links verified byte-identical files from previous backup version on same drive.
- PARALLEL MULTI-DRIVE COPY: Copies to multiple physical targets (e.g. C: and D:) concurrently.
- CROSS-PROCESS LOCKING: Prevents GUI and Windows Task Scheduler from colliding.
- ATOMIC STAGING: Backups are copied into `.staging_*` and renamed only after completion.
- SAFE PRUNING & PINNING: Older unpinned versions beyond `max_versions` (default 5 = latest + 4 old)
  are deleted ONLY after the new version is safely in place; pinned versions are never pruned.
- OVERLAP & SPACE GUARDS: Prevents infinite recursive copy and low-disk partial writes.
- PER-TARGET CHANGE TRACKING: Recovers missing drives automatically once reconnected.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any, Callable
import uuid

from .config import (
    BackupLock,
    BackupLockError,
    StateStore,
    atomic_write_json,
    format_bytes,
    portabilize_path,
    resolve_restore_target_path,
    sanitize_folder_name,
    win_long_path,
    win_walk_root,
)
from .hasher import (
    SnapshotFile,
    SourceSnapshot,
    compute_file_sha256,
    compute_snapshot_digest,
    scan_sources,
)
from .i18n import t
from .models import (
    AppConfig,
    GameBackupResult,
    GameEntry,
    RestoreResult,
    TargetBackupOutcome,
    VersionInfo,
)


META_FILENAME = "_backup_meta.json"
VERSION_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})(?:_(\d+))?$")
STAGING_PREFIX = ".staging_"
PRE_RESTORE_PREFIX = "_pre_restore_"


ProgressCallback = Callable[[str], None]


def _handle_remove_readonly(func, path, exc_info):
    """Ensure read-only files inside old backup folders can be pruned on Windows."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise


def remove_tree_safe(path: Path) -> None:
    """Safely delete a backup directory (including read-only files and long paths on Windows)."""
    long_p = win_long_path(path)
    if not os.path.exists(long_p):
        return
    try:
        shutil.rmtree(long_p, onexc=_handle_remove_readonly)
    except TypeError:
        shutil.rmtree(long_p, onerror=_handle_remove_readonly)


def _copy_file_readonly_safe(src: Path, dst: Path, *, retry_delay: float = 2.0) -> None:
    """Copy a file preserving metadata, supporting Windows long paths and locked-file retry."""
    src_long = win_long_path(src)
    dst_long = win_long_path(dst)
    os.makedirs(win_long_path(dst.parent), exist_ok=True)
    if os.path.exists(dst_long):
        try:
            os.chmod(dst_long, stat.S_IWRITE)
        except OSError:
            pass

    for attempt in range(2):
        try:
            shutil.copy2(src_long, dst_long)
            return
        except PermissionError as exc:
            if attempt == 0 and retry_delay > 0:
                time.sleep(retry_delay)
                continue
            raise PermissionError(t("err_file_locked", name=src.name)) from exc


def paths_overlap(path_a: Path | str, path_b: Path | str) -> bool:
    """Return True if path_a and path_b are equal or one is nested inside the other."""
    try:
        exp_a = os.path.expandvars(os.path.expanduser(str(path_a)))
        exp_b = os.path.expandvars(os.path.expanduser(str(path_b)))
        a = Path(os.path.normcase(os.path.normpath(os.path.abspath(exp_a))))
        b = Path(os.path.normcase(os.path.normpath(os.path.abspath(exp_b))))
        return a == b or a.is_relative_to(b) or b.is_relative_to(a)
    except (ValueError, OSError):
        return False


def _rename_dir_with_retry(src: Path, dst: Path, *, retries: int = 3) -> None:
    """Atomically rename a directory with brief retries against transient Windows Defender locks."""
    src_long = win_long_path(src)
    dst_long = win_long_path(dst)
    delays = (0.2, 0.5, 1.0)
    for attempt in range(retries + 1):
        try:
            os.replace(src_long, dst_long)
            return
        except PermissionError:
            if attempt < retries:
                time.sleep(delays[min(attempt, len(delays) - 1)])
                continue
            raise


def _assign_source_subdirs(existing_sources: list[Path]) -> list[tuple[Path, str]]:
    """Assign each source path a clean, collision-free folder name inside a backup version."""
    used: dict[str, int] = {}
    mappings: list[tuple[Path, str]] = []
    for src in existing_sources:
        base_name = sanitize_folder_name(src.name if src.is_dir() else src.parent.name or "save")
        key = base_name.lower()
        count = used.get(key, 0) + 1
        used[key] = count
        subdir = base_name if count == 1 else f"{base_name}_{count}"
        mappings.append((src, subdir))
    return mappings


def _is_target_drive_available(target_root: Path) -> bool:
    """Check whether the drive/root of target_root currently exists."""
    anchor = target_root.anchor
    if anchor:
        return Path(anchor).exists()
    return True


def _check_free_space(target_root: Path, needed_bytes: int, min_free_mb: int) -> tuple[bool, int]:
    """Return (has_enough_space, free_bytes) for target_root's drive."""
    probe = target_root if target_root.exists() else (Path(target_root.anchor) if target_root.anchor else target_root.parent)
    try:
        free_bytes = shutil.disk_usage(str(probe)).free
    except OSError:
        return True, 0
    required = max(0, needed_bytes) + max(0, min_free_mb) * 1024 * 1024
    return free_bytes >= required, free_bytes


def _cleanup_stale_staging(game_dir: Path, max_age_seconds: int = 3600) -> None:
    """Remove abandoned `.staging_*` directories left by a prior crash/power loss."""
    if not _lp_exists(game_dir):
        return
    now = time.time()
    try:
        for child_long in Path(win_walk_root(game_dir)).iterdir():
            if child_long.is_dir() and child_long.name.startswith(STAGING_PREFIX):
                child = game_dir / child_long.name
                try:
                    age = now - os.stat(win_long_path(child)).st_mtime
                    if age > max_age_seconds:
                        remove_tree_safe(child)
                except OSError:
                    pass
    except OSError:
        pass


def _version_sort_key(name: str) -> tuple[str, int, str]:
    """Chronological sort key for version names (handles arbitrary numeric suffixes)."""
    m = VERSION_DIR_RE.match(name)
    if m:
        return (m.group(1), int(m.group(2) or 0), name)
    return (name, 0, name)


def _list_version_dirs(game_dir: Path) -> list[Path]:
    """Return valid backup version directories sorted newest-first."""
    if not _lp_exists(game_dir):
        return []
    versions: list[Path] = []
    try:
        for child_long in Path(win_walk_root(game_dir)).iterdir():
            if not child_long.is_dir():
                continue
            name = child_long.name
            if name.startswith(STAGING_PREFIX) or name.startswith(PRE_RESTORE_PREFIX):
                continue
            child = game_dir / name
            if VERSION_DIR_RE.match(name) or _lp_exists(child / META_FILENAME):
                versions.append(child)
    except OSError:
        return []
    versions.sort(key=lambda p: _version_sort_key(p.name), reverse=True)
    return versions


def _read_version_meta(ver_dir: Path) -> dict[str, Any]:
    """Safely read `_backup_meta.json` from a version folder."""
    meta_path = ver_dir / META_FILENAME
    if not _lp_exists(meta_path):
        return {}
    try:
        with open(win_long_path(meta_path), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _is_version_pinned(ver_dir: Path) -> bool:
    """Return True if a version directory is marked pinned in `_backup_meta.json`."""
    return bool(_read_version_meta(ver_dir).get("pinned", False))


def _pick_version_name(game_dir: Path, base_timestamp: str) -> str:
    """Pick a strictly newer version directory name even across rapid same-second runs."""
    existing = _list_version_dirs(game_dir)
    max_suffix = -1
    for ver_dir in existing:
        m = VERSION_DIR_RE.match(ver_dir.name)
        if m and m.group(1) == base_timestamp:
            suffix_num = int(m.group(2) or 0)
            if suffix_num > max_suffix:
                max_suffix = suffix_num
    if max_suffix < 0:
        return base_timestamp
    return f"{base_timestamp}_{max_suffix + 1:02d}"


def _pick_unique_child_dir(parent_dir: Path, base_name: str) -> Path:
    """Pick a non-colliding directory path under parent_dir."""
    candidate = parent_dir / base_name
    if not candidate.exists():
        return candidate
    for idx in range(1, 100):
        c = parent_dir / f"{base_name}_{idx:02d}"
        if not c.exists():
            return c
    return parent_dir / f"{base_name}_{uuid.uuid4().hex[:6]}"


def _dir_size_and_count(directory: Path) -> tuple[int, int]:
    """Count files and bytes in a directory (excluding metadata file)."""
    count = 0
    total = 0
    for root, _, filenames in os.walk(win_walk_root(directory)):
        for fname in filenames:
            if fname == META_FILENAME:
                continue
            p = Path(root) / fname
            try:
                total += os.stat(win_long_path(p)).st_size
                count += 1
            except OSError:
                pass
    return count, total


def _lp_exists(path: Path | str) -> bool:
    return os.path.exists(win_long_path(path))


def _lp_is_dir(path: Path | str) -> bool:
    return os.path.isdir(win_long_path(path))


def _lp_is_file(path: Path | str) -> bool:
    return os.path.isfile(win_long_path(path))


def _quick_version_file_map(ver_dir: Path) -> dict[str, str]:
    """Build lightweight relative-path -> 'size:mtime_ns' map for legacy versions lacking `file_hashes`."""
    mapping: dict[str, str] = {}
    if not _lp_exists(ver_dir):
        return mapping
    try:
        walk_root = win_walk_root(ver_dir)
        walk_root_p = Path(walk_root)
        for root, _, filenames in os.walk(walk_root):
            root_p = Path(root)
            rel_root = root_p.relative_to(walk_root_p)
            for fname in filenames:
                if fname == META_FILENAME and rel_root == Path("."):
                    continue
                rel_key = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
                try:
                    st = os.stat(win_long_path(root_p / fname))
                    mapping[rel_key] = f"sz:{st.st_size}:{st.st_mtime_ns}"
                except OSError:
                    continue
    except OSError:
        pass
    return mapping


def _display_rel_filename(rel_key: str) -> str:
    """Shorten '<subdir>/<file>' to '<file>' for readable UI change summaries."""
    if "/" in rel_key:
        return rel_key.split("/", 1)[1]
    return rel_key


def resolve_restore_mappings(
    version: VersionInfo,
    *,
    adapt_paths: bool = True,
    roots_override: dict[str, Path] | None = None,
) -> list[tuple[dict[str, Any], Path, bool]]:
    """Return `(mapping_entry, resolved_target_path, was_adapted)` for every source in `version`."""
    resolved: list[tuple[dict[str, Any], Path, bool]] = []
    for entry in version.source_mappings:
        target_path, was_adapted = resolve_restore_target_path(
            entry,
            adapt_paths=adapt_paths,
            roots_override=roots_override,
        )
        resolved.append((entry, target_path, was_adapted))
    return resolved


class BackupEngine:
    """Executes copy-only versioned backups, hardlink deduplication, pinning, and safe restores."""

    def __init__(
        self,
        config: AppConfig,
        state_store: StateStore,
        logger: logging.Logger | None = None,
        *,
        retry_delay: float = 2.0,
    ) -> None:
        self.config = config
        self.state_store = state_store
        self.logger = logger or logging.getLogger("saveguard")
        self.retry_delay = retry_delay

    def _merged_excludes(self, game: GameEntry) -> list[str]:
        return [*self.config.global_exclude_patterns, *game.exclude_patterns]

    def _needs_backup_for_target(
        self,
        game: GameEntry,
        target_root: str,
        digest: str,
    ) -> tuple[bool, str | None]:
        """Check whether `target_root` already holds the exact current `digest` under current game folder."""
        rec = self.state_store.get_target_state(game.id, target_root)
        if not rec:
            return True, None
        if rec.get("last_hash") != digest:
            return True, None
        last_path_str = rec.get("last_version_path")
        if not last_path_str:
            return True, None
        last_path = Path(last_path_str)
        if not _lp_exists(last_path) or not _lp_is_dir(last_path):
            return True, None
        expected_game_dir = Path(target_root) / sanitize_folder_name(game.name)
        try:
            if os.path.normcase(str(last_path.parent.resolve())) != os.path.normcase(
                str(expected_game_dir.resolve())
            ):
                return True, None
        except OSError:
            return True, None
        return False, rec.get("last_version_name")

    def rename_game_backups(
        self,
        game_id: str,
        old_name: str,
        new_name: str,
        *,
        use_lock: bool = True,
    ) -> tuple[bool, str]:
        """Migrate existing backup folder(s) and state paths when a game is renamed."""
        if use_lock:
            try:
                with BackupLock(self.state_store.data_dir):
                    return self._rename_game_backups_locked(game_id, old_name, new_name)
            except BackupLockError as exc:
                return False, str(exc)
        return self._rename_game_backups_locked(game_id, old_name, new_name)

    def _rename_game_backups_locked(
        self,
        game_id: str,
        old_name: str,
        new_name: str,
    ) -> tuple[bool, str]:
        old_safe = sanitize_folder_name(old_name)
        new_safe = sanitize_folder_name(new_name)
        if old_safe.lower() == new_safe.lower():
            for target_root_str in self.config.backup_targets:
                self.state_store.update_game_rename(
                    game_id, new_name, target_root_str, Path(target_root_str) / new_safe
                )
            self.state_store.save()
            return True, ""

        # Pre-check all targets BEFORE moving any folder so partial split-brain renames cannot occur
        planned: list[tuple[str, Path, Path]] = []
        conflicts: list[str] = []
        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root):
                continue
            old_dir = target_root / old_safe
            new_dir = target_root / new_safe
            if not _lp_exists(old_dir):
                continue
            if _lp_exists(new_dir):
                conflicts.append(str(new_dir))
                continue
            planned.append((target_root_str, old_dir, new_dir))

        if conflicts:
            return False, t("err_rename_conflicts", conflicts=", ".join(conflicts))

        moved_pairs: list[tuple[str, Path, Path]] = []
        for target_root_str, old_dir, new_dir in planned:
            try:
                _rename_dir_with_retry(old_dir, new_dir)
                moved_pairs.append((target_root_str, old_dir, new_dir))
            except OSError as exc:
                # Roll back previously moved targets to avoid split-brain across drives
                for _, prev_old, prev_new in reversed(moved_pairs):
                    try:
                        _rename_dir_with_retry(prev_new, prev_old)
                    except OSError as rb_err:
                        self.logger.error("Rename rollback failed (%s -> %s): %s", prev_new, prev_old, rb_err)
                return False, t("err_rename_conflicts", conflicts=f"{old_dir} ({exc})")

        for target_root_str, old_dir, new_dir in moved_pairs:
            self.state_store.update_game_rename(game_id, new_name, target_root_str, new_dir)
            self.logger.info("Backup folder moved: %s -> %s", old_dir, new_dir)

        self.state_store.save()
        if moved_pairs:
            return True, t("msg_rename_moved", name=new_safe)
        return True, ""

    def _link_or_copy_file(
        self,
        sf: SnapshotFile,
        dest_file: Path,
        *,
        prev_ver_dir: Path | None,
        subdir_name: str,
        prev_file_hashes: dict[str, str],
    ) -> bool:
        """Hardlink `dest_file` from `prev_ver_dir` if cryptographically identical, else physical copy."""
        if self.config.use_hardlinks and prev_ver_dir is not None and sf.file_hash:
            prev_file = prev_ver_dir / subdir_name / sf.rel_path
            prev_long = win_long_path(prev_file)
            try:
                if os.path.exists(prev_long):
                    st_prev = os.stat(prev_long)
                    if st_prev.st_size == sf.size:
                        rel_key = f"{subdir_name}/{sf.rel_path.as_posix()}"
                        known_hash = prev_file_hashes.get(rel_key)
                        if not known_hash:
                            known_hash = compute_file_sha256(prev_file, retry_delay=0.0)
                        if known_hash == sf.file_hash:
                            dst_long = win_long_path(dest_file)
                            os.makedirs(win_long_path(dest_file.parent), exist_ok=True)
                            os.link(prev_long, dst_long)
                            return True
            except OSError:
                # Gracefully fall back to normal copy (e.g. exFAT/FAT32 or link limit reached)
                pass

        _copy_file_readonly_safe(sf.abs_path, dest_file, retry_delay=self.retry_delay)
        return False

    def _copy_to_single_target(
        self,
        game: GameEntry,
        target_root_str: str,
        snapshot: SourceSnapshot,
        source_mappings: list[tuple[Path, str]],
        safe_game_name: str,
        base_timestamp: str,
        created_iso: str,
        progress_cb: ProgressCallback | None,
    ) -> tuple[TargetBackupOutcome, dict[str, Any] | None]:
        """Execute staging copy/hardlink, commit, and unpinned pruning on a single target root."""
        target_root = Path(target_root_str)

        has_space, free_bytes = _check_free_space(
            target_root, snapshot.total_bytes, self.config.min_free_space_mb
        )
        if not has_space:
            msg = t(
                "err_low_disk_space",
                target=target_root_str,
                free=format_bytes(free_bytes),
                needed=format_bytes(snapshot.total_bytes),
                margin=self.config.min_free_space_mb,
            )
            self.logger.error("[%s] %s", game.name, msg)
            return TargetBackupOutcome(target_root=target_root_str, status="error", message=msg), None

        if progress_cb:
            progress_cb(f"{game.name} -> {target_root_str}")

        game_dir = target_root / safe_game_name
        staging_dir = game_dir / f"{STAGING_PREFIX}{base_timestamp}_{uuid.uuid4().hex[:6]}"

        try:
            os.makedirs(win_long_path(game_dir), exist_ok=True)
            _cleanup_stale_staging(game_dir)

            existing_before = _list_version_dirs(game_dir)
            prev_ver_dir = existing_before[0] if (self.config.use_hardlinks and existing_before) else None
            prev_file_hashes: dict[str, str] = {}
            if prev_ver_dir is not None:
                raw_fh = _read_version_meta(prev_ver_dir).get("file_hashes")
                if isinstance(raw_fh, dict):
                    prev_file_hashes = {str(k): str(v) for k, v in raw_fh.items() if isinstance(v, str)}

            os.makedirs(win_long_path(staging_dir), exist_ok=False)

            hardlinked_count = 0
            copied_bytes = 0
            new_file_hashes: dict[str, str] = {}

            for sf in snapshot.files:
                _, subdir_name = source_mappings[sf.source_index]
                dest_file = staging_dir / subdir_name / sf.rel_path
                rel_key = f"{subdir_name}/{sf.rel_path.as_posix()}"
                if sf.file_hash:
                    new_file_hashes[rel_key] = sf.file_hash
                linked = self._link_or_copy_file(
                    sf,
                    dest_file,
                    prev_ver_dir=prev_ver_dir,
                    subdir_name=subdir_name,
                    prev_file_hashes=prev_file_hashes,
                )
                if linked:
                    hardlinked_count += 1
                else:
                    copied_bytes += sf.size

            meta_payload: dict[str, Any] = {
                "game_id": game.id,
                "game_name": game.name,
                "created_at": created_iso,
                "content_hash": snapshot.digest,
                "file_count": snapshot.file_count,
                "total_bytes": snapshot.total_bytes,
                "hardlinked_count": hardlinked_count,
                "copied_bytes": copied_bytes,
                "pinned": False,
                "note": "",
                "source_mappings": [
                    {
                        "source": str(src_path),
                        "portable_source": portabilize_path(str(src_path)),
                        "subdir": subdir_name,
                        "is_file": src_path.is_file(),
                    }
                    for src_path, subdir_name in source_mappings
                ],
                "file_hashes": new_file_hashes,
            }
            with open(win_long_path(staging_dir / META_FILENAME), "w", encoding="utf-8") as fh:
                fh.write(json.dumps(meta_payload, ensure_ascii=False, indent=2))

            version_name = _pick_version_name(game_dir, base_timestamp)
            final_dir = game_dir / version_name
            _rename_dir_with_retry(staging_dir, final_dir)

            # Prune old UNPINNED versions ONLY AFTER the new version is safely committed
            pruned: list[str] = []
            all_versions = _list_version_dirs(game_dir)
            unpinned_versions = [v for v in all_versions if not _is_version_pinned(v)]
            max_keep = self.config.max_versions
            if len(unpinned_versions) > max_keep:
                for old_dir in unpinned_versions[max_keep:]:
                    try:
                        remove_tree_safe(old_dir)
                        pruned.append(old_dir.name)
                    except OSError as prune_err:
                        self.logger.warning(
                            "[%s] Old version could not be pruned (%s): %s",
                            game.name,
                            old_dir,
                            prune_err,
                        )

            state_update = {
                "target_root": target_root_str,
                "content_hash": snapshot.digest,
                "version_name": version_name,
                "version_path": str(final_dir),
                "backed_up_at": created_iso,
                "file_count": snapshot.file_count,
                "total_bytes": snapshot.total_bytes,
                "stat_signature": snapshot.stat_signature,
            }

            msg = t(
                "msg_backed_up",
                ver=version_name,
                files=snapshot.file_count,
                size=format_bytes(snapshot.total_bytes),
            )
            if hardlinked_count > 0:
                msg += t("msg_hardlinked_suffix", count=hardlinked_count)
            if pruned:
                msg += t("msg_pruned_suffix", count=len(pruned))
            self.logger.info("[%s] [%s] %s", game.name, target_root_str, msg)

            return (
                TargetBackupOutcome(
                    target_root=target_root_str,
                    status="backed_up",
                    version_name=version_name,
                    version_path=str(final_dir),
                    pruned_versions=pruned,
                    file_count=snapshot.file_count,
                    total_bytes=snapshot.total_bytes,
                    hardlinked_count=hardlinked_count,
                    copied_bytes=copied_bytes,
                    message=msg,
                ),
                state_update,
            )
        except Exception as exc:
            if staging_dir.exists():
                try:
                    remove_tree_safe(staging_dir)
                except OSError:
                    pass
            msg = t("err_copy_failed", target=target_root_str, err=exc)
            self.logger.error("[%s] %s", game.name, msg)
            return TargetBackupOutcome(target_root=target_root_str, status="error", message=msg), None

    def backup_game(
        self,
        game: GameEntry,
        *,
        force: bool = False,
        progress_cb: ProgressCallback | None = None,
        save_state: bool = True,
    ) -> GameBackupResult:
        """Scan a game's save folder(s) and copy/hardlink to all configured targets concurrently if changed."""
        if progress_cb:
            progress_cb(f"{game.name}: ...")

        excludes = self._merged_excludes(game)
        try:
            snapshot: SourceSnapshot = scan_sources(
                game.source_paths,
                excludes,
                retry_delay=self.retry_delay,
                compute_hash=False,
            )
        except Exception as exc:
            msg = t("err_read_sources", err=exc)
            self.logger.error("[%s] %s", game.name, msg)
            outcomes = [
                TargetBackupOutcome(target_root=t_root, status="error", message=msg)
                for t_root in self.config.backup_targets
            ]
            return GameBackupResult(game_id=game.id, game_name=game.name, outcomes=outcomes)

        if not snapshot.existing_sources:
            msg = t("err_missing_source")
            self.logger.warning("[%s] %s (%s)", game.name, msg, game.source_paths)
            outcomes = [
                TargetBackupOutcome(
                    target_root=t_root,
                    status="skipped_missing_source",
                    message=msg,
                )
                for t_root in self.config.backup_targets
            ]
            return GameBackupResult(game_id=game.id, game_name=game.name, outcomes=outcomes)

        if snapshot.file_count == 0:
            msg = t("msg_empty_source")
            self.logger.info("[%s] %s", game.name, msg)
            outcomes = [
                TargetBackupOutcome(
                    target_root=t_root,
                    status="skipped_empty",
                    message=msg,
                )
                for t_root in self.config.backup_targets
            ]
            return GameBackupResult(game_id=game.id, game_name=game.name, outcomes=outcomes)

        # Fast stat pre-check: skip reading file bytes when (path, size, mtime_ns) signature is unchanged
        if not force and snapshot.stat_signature:
            cached_digest = self.state_store.get_cached_digest(game.id, snapshot.stat_signature)
            if cached_digest:
                fast_outcomes: list[TargetBackupOutcome] = []
                fast_all_unchanged = True
                for target_root_str in self.config.backup_targets:
                    target_root = Path(target_root_str)
                    if any(paths_overlap(src, target_root) for src in snapshot.existing_sources):
                        fast_all_unchanged = False
                        break
                    if not _is_target_drive_available(target_root):
                        fast_all_unchanged = False
                        break
                    needed, existing_ver = self._needs_backup_for_target(
                        game, target_root_str, cached_digest
                    )
                    if needed:
                        fast_all_unchanged = False
                        break
                    fast_outcomes.append(
                        TargetBackupOutcome(
                            target_root=target_root_str,
                            status="unchanged",
                            version_name=existing_ver,
                            file_count=snapshot.file_count,
                            total_bytes=snapshot.total_bytes,
                            message=t("msg_unchanged"),
                        )
                    )
                if fast_all_unchanged and len(fast_outcomes) == len(self.config.backup_targets):
                    return GameBackupResult(
                        game_id=game.id,
                        game_name=game.name,
                        content_hash=cached_digest,
                        file_count=snapshot.file_count,
                        total_bytes=snapshot.total_bytes,
                        outcomes=fast_outcomes,
                    )

        # Full SHA-256 content verification (also populates per-file hashes for NTFS hardlinking)
        try:
            compute_snapshot_digest(snapshot, retry_delay=self.retry_delay)
        except Exception as exc:
            msg = t("err_read_sources", err=exc)
            self.logger.error("[%s] %s", game.name, msg)
            outcomes = [
                TargetBackupOutcome(target_root=t_root, status="error", message=msg)
                for t_root in self.config.backup_targets
            ]
            return GameBackupResult(game_id=game.id, game_name=game.name, outcomes=outcomes)

        prev_cached = self.state_store.get_cached_digest(game.id, snapshot.stat_signature)
        digest_cache_changed = (prev_cached != snapshot.digest)
        if digest_cache_changed:
            self.state_store.set_cached_digest(
                game.id, game.name, snapshot.stat_signature, snapshot.digest
            )

        now_dt = datetime.now()
        base_timestamp = now_dt.strftime("%Y-%m-%d_%H-%M-%S")
        created_iso = now_dt.isoformat(timespec="seconds")
        safe_game_name = sanitize_folder_name(game.name)
        source_mappings = _assign_source_subdirs(snapshot.existing_sources)

        # Pre-check each target on the main thread; collect targets requiring actual disk copy
        outcomes_by_idx: dict[int, TargetBackupOutcome] = {}
        copy_jobs: list[tuple[int, str]] = []

        for idx, target_root_str in enumerate(self.config.backup_targets):
            target_root = Path(target_root_str)

            if any(paths_overlap(src, target_root) for src in snapshot.existing_sources):
                msg = t("err_paths_overlap", target=target_root_str)
                self.logger.error("[%s] %s", game.name, msg)
                outcomes_by_idx[idx] = TargetBackupOutcome(
                    target_root=target_root_str, status="error", message=msg
                )
                continue

            if not _is_target_drive_available(target_root):
                msg = t("err_drive_unavailable", target=target_root_str)
                self.logger.error("[%s] %s", game.name, msg)
                outcomes_by_idx[idx] = TargetBackupOutcome(
                    target_root=target_root_str, status="error", message=msg
                )
                continue

            if not force:
                needed, existing_ver = self._needs_backup_for_target(
                    game, target_root_str, snapshot.digest
                )
                if not needed:
                    outcomes_by_idx[idx] = TargetBackupOutcome(
                        target_root=target_root_str,
                        status="unchanged",
                        version_name=existing_ver,
                        file_count=snapshot.file_count,
                        total_bytes=snapshot.total_bytes,
                        message=t("msg_unchanged"),
                    )
                    continue

            copy_jobs.append((idx, target_root_str))

        state_updates: list[dict[str, Any]] = []
        if len(copy_jobs) == 1:
            idx, t_str = copy_jobs[0]
            outcome, st_upd = self._copy_to_single_target(
                game,
                t_str,
                snapshot,
                source_mappings,
                safe_game_name,
                base_timestamp,
                created_iso,
                progress_cb,
            )
            outcomes_by_idx[idx] = outcome
            if st_upd is not None:
                state_updates.append(st_upd)
        elif len(copy_jobs) >= 2:
            max_workers = min(4, len(copy_jobs))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [
                    (
                        idx,
                        pool.submit(
                            self._copy_to_single_target,
                            game,
                            t_str,
                            snapshot,
                            source_mappings,
                            safe_game_name,
                            base_timestamp,
                            created_iso,
                            progress_cb,
                        ),
                    )
                    for idx, t_str in copy_jobs
                ]
                for idx, fut in futures:
                    outcome, st_upd = fut.result()
                    outcomes_by_idx[idx] = outcome
                    if st_upd is not None:
                        state_updates.append(st_upd)

        for upd in state_updates:
            self.state_store.set_target_state(
                game.id,
                game.name,
                upd["target_root"],
                content_hash=upd["content_hash"],
                version_name=upd["version_name"],
                version_path=upd["version_path"],
                backed_up_at=upd["backed_up_at"],
                file_count=upd["file_count"],
                total_bytes=upd["total_bytes"],
                stat_signature=upd["stat_signature"],
            )

        if state_updates or (save_state and digest_cache_changed):
            self.state_store.save()
        ordered_outcomes = [outcomes_by_idx[i] for i in range(len(self.config.backup_targets))]
        return GameBackupResult(
            game_id=game.id,
            game_name=game.name,
            content_hash=snapshot.digest,
            file_count=snapshot.file_count,
            total_bytes=snapshot.total_bytes,
            outcomes=ordered_outcomes,
        )

    def backup_all(
        self,
        *,
        game_ids: set[str] | None = None,
        force: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> list[GameBackupResult]:
        """Run backup for all enabled games under a cross-process lock."""
        with BackupLock(self.state_store.data_dir):
            self.state_store.reload()
            selected = [
                g
                for g in self.config.games
                if (game_ids is None and g.enabled) or (game_ids is not None and g.id in game_ids)
            ]
            results: list[GameBackupResult] = []
            for idx, game in enumerate(selected, start=1):
                if progress_cb:
                    progress_cb(f"[{idx}/{len(selected)}] {game.name}")
                results.append(
                    self.backup_game(
                        game,
                        force=force,
                        progress_cb=progress_cb,
                        save_state=False,
                    )
                )

            backed_up_count = sum(1 for r in results if r.any_backed_up)
            unchanged_count = sum(1 for r in results if r.all_unchanged)
            error_count = sum(1 for r in results if r.any_error)
            summary = t(
                "summary_run",
                backed=backed_up_count,
                unchanged=unchanged_count,
                errors=error_count,
            )
            self.state_store.set_last_run(datetime.now().isoformat(timespec="seconds"), summary)
            self.state_store.save()
            self.logger.info("Backup run finished: %s", summary)
            return results

    def update_version_metadata(
        self,
        version_path: Path | str,
        *,
        pinned: bool | None = None,
        note: str | None = None,
        sync_across_targets: bool = False,
        game_name: str | None = None,
        use_lock: bool = True,
    ) -> list[str]:
        """Pin/unpin or update the user note on a backup version (optionally syncing C: & D: copies)."""
        if use_lock:
            with BackupLock(self.state_store.data_dir):
                return self._update_version_metadata_locked(
                    version_path,
                    pinned=pinned,
                    note=note,
                    sync_across_targets=sync_across_targets,
                    game_name=game_name,
                )
        return self._update_version_metadata_locked(
            version_path,
            pinned=pinned,
            note=note,
            sync_across_targets=sync_across_targets,
            game_name=game_name,
        )

    def _update_version_metadata_locked(
        self,
        version_path: Path | str,
        *,
        pinned: bool | None = None,
        note: str | None = None,
        sync_across_targets: bool = False,
        game_name: str | None = None,
    ) -> list[str]:
        primary_dir = Path(version_path)
        target_dirs: list[Path] = []
        seen_norms: set[str] = set()

        def _add_dir(p: Path) -> None:
            if not p.exists() or not p.is_dir():
                return
            norm = os.path.normcase(os.path.abspath(str(p)))
            if norm not in seen_norms:
                seen_norms.add(norm)
                target_dirs.append(p)

        _add_dir(primary_dir)
        if sync_across_targets and game_name:
            safe_name = sanitize_folder_name(game_name)
            ver_name = primary_dir.name
            for t_root_str in self.config.backup_targets:
                t_root = Path(t_root_str)
                if _is_target_drive_available(t_root):
                    _add_dir(t_root / safe_name / ver_name)

        updated: list[str] = []
        for vdir in target_dirs:
            meta = _read_version_meta(vdir)
            if not meta:
                meta = {
                    "game_name": game_name or vdir.parent.name,
                    "created_at": vdir.name,
                }
            if pinned is not None:
                meta["pinned"] = bool(pinned)
            if note is not None:
                meta["note"] = str(note).strip()
            atomic_write_json(vdir / META_FILENAME, meta)
            updated.append(str(vdir))
        return updated

    def list_versions(self, game: GameEntry, *, include_diffs: bool = True) -> list[VersionInfo]:
        """Inspect all configured backup targets and list available versions with optional change diffs."""
        safe_game_name = sanitize_folder_name(game.name)
        versions: list[VersionInfo] = []

        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root):
                continue
            game_dir = target_root / safe_game_name
            target_versions: list[VersionInfo] = []
            target_file_maps: list[tuple[dict[str, str], bool]] = []  # (map, is_sha256)

            for ver_dir in _list_version_dirs(game_dir):
                meta = _read_version_meta(ver_dir)
                created_at = str(meta.get("created_at") or ver_dir.name)
                content_hash = str(meta.get("content_hash") or "")
                file_count = int(meta.get("file_count") or 0)
                total_bytes = int(meta.get("total_bytes") or 0)
                pinned = bool(meta.get("pinned", False))
                note = str(meta.get("note") or "")
                raw_map = meta.get("source_mappings") or []
                source_mappings = raw_map if isinstance(raw_map, list) else []

                if file_count == 0 and total_bytes == 0:
                    file_count, total_bytes = _dir_size_and_count(ver_dir)

                vi = VersionInfo(
                    game_name=game.name,
                    target_root=target_root_str,
                    version_name=ver_dir.name,
                    version_path=str(ver_dir),
                    created_at=created_at,
                    content_hash=content_hash,
                    file_count=file_count,
                    total_bytes=total_bytes,
                    source_mappings=source_mappings,
                    pinned=pinned,
                    note=note,
                )
                target_versions.append(vi)

                if include_diffs:
                    raw_fh = meta.get("file_hashes")
                    if isinstance(raw_fh, dict) and raw_fh:
                        fmap = {str(k): str(v) for k, v in raw_fh.items() if isinstance(v, str)}
                        target_file_maps.append((fmap, True))
                    else:
                        target_file_maps.append((_quick_version_file_map(ver_dir), False))

            if include_diffs and target_versions:
                n = len(target_versions)
                for idx, vi in enumerate(target_versions):
                    if idx == n - 1:
                        vi.is_initial = True
                        vi.has_diff = True
                        continue
                    curr_map, curr_sha = target_file_maps[idx]
                    prev_map, prev_sha = target_file_maps[idx + 1]
                    # If one uses SHA-256 and the other legacy stat fallback, compare using quick stat maps for consistency
                    if curr_sha != prev_sha:
                        curr_cmp = _quick_version_file_map(Path(vi.version_path))
                        prev_cmp = _quick_version_file_map(Path(target_versions[idx + 1].version_path))
                    else:
                        curr_cmp = curr_map
                        prev_cmp = prev_map

                    curr_keys = set(curr_cmp.keys())
                    prev_keys = set(prev_cmp.keys())
                    added = sorted(_display_rel_filename(k) for k in (curr_keys - prev_keys))
                    removed = sorted(_display_rel_filename(k) for k in (prev_keys - curr_keys))
                    modified: list[str] = []
                    unchanged = 0
                    for k in sorted(curr_keys & prev_keys):
                        if curr_cmp[k] == prev_cmp[k]:
                            unchanged += 1
                        else:
                            modified.append(_display_rel_filename(k))

                    vi.added_files = added
                    vi.modified_files = modified
                    vi.removed_files = removed
                    vi.unchanged_count = unchanged
                    vi.has_diff = True

            versions.extend(target_versions)

        versions.sort(key=lambda v: (_version_sort_key(v.version_name), v.target_root), reverse=True)
        return versions

    def has_sibling_version(self, version: VersionInfo) -> bool:
        """Return True if another configured target drive also holds a backup with the same version name."""
        safe_name = sanitize_folder_name(version.game_name)
        primary_norm = os.path.normcase(os.path.abspath(version.version_path))
        for t_root_str in self.config.backup_targets:
            t_root = Path(t_root_str)
            if not _is_target_drive_available(t_root):
                continue
            cand = t_root / safe_name / version.version_name
            if cand.exists() and cand.is_dir():
                if os.path.normcase(os.path.abspath(str(cand))) != primary_norm:
                    return True
        return False

    def delete_version(
        self,
        version: VersionInfo,
        *,
        game_id: str | None = None,
        sync_across_targets: bool = False,
        force_pinned: bool = False,
    ) -> tuple[bool, int, str]:
        """Safely delete a backup version (optionally across sibling targets) under BackupLock."""
        try:
            with BackupLock(self.state_store.data_dir):
                return self._delete_version_locked(
                    version,
                    game_id=game_id,
                    sync_across_targets=sync_across_targets,
                    force_pinned=force_pinned,
                )
        except BackupLockError as exc:
            return False, 0, str(exc)

    def _delete_version_locked(
        self,
        version: VersionInfo,
        *,
        game_id: str | None = None,
        sync_across_targets: bool = False,
        force_pinned: bool = False,
    ) -> tuple[bool, int, str]:
        primary_dir = Path(version.version_path)
        targets_to_delete: list[tuple[str, Path]] = []
        seen_norms: set[str] = set()

        def _collect(t_root_str: str, vdir: Path) -> None:
            if not vdir.exists() or not vdir.is_dir():
                return
            if not (VERSION_DIR_RE.match(vdir.name) or (vdir / META_FILENAME).exists()):
                return
            norm = os.path.normcase(os.path.abspath(str(vdir)))
            if norm not in seen_norms:
                seen_norms.add(norm)
                targets_to_delete.append((t_root_str, vdir))

        _collect(version.target_root, primary_dir)
        if sync_across_targets:
            safe_name = sanitize_folder_name(version.game_name)
            for t_root_str in self.config.backup_targets:
                t_root = Path(t_root_str)
                if _is_target_drive_available(t_root):
                    _collect(t_root_str, t_root / safe_name / version.version_name)

        if not targets_to_delete:
            return False, 0, t("err_restore_missing_dir", path=primary_dir)

        if not force_pinned:
            for _, vdir in targets_to_delete:
                if _is_version_pinned(vdir):
                    return False, 0, t("err_delete_pinned_version")

        resolved_game_id = game_id
        if not resolved_game_id:
            meta0 = _read_version_meta(primary_dir)
            if meta0.get("game_id"):
                resolved_game_id = str(meta0["game_id"])
            else:
                matched = next((g for g in self.config.games if g.name == version.game_name), None)
                if matched:
                    resolved_game_id = matched.id

        deleted_count = 0
        self.state_store.reload()
        for t_root_str, vdir in targets_to_delete:
            game_dir = vdir.parent
            try:
                remove_tree_safe(vdir)
                deleted_count += 1
                self.logger.info("[%s] Backup version deleted: %s", version.game_name, vdir)
            except OSError as exc:
                return False, deleted_count, t("err_delete_version_failed", err=exc)

            if resolved_game_id:
                remaining = _list_version_dirs(game_dir)
                replacement: dict[str, Any] | None = None
                if remaining:
                    newest = remaining[0]
                    n_meta = _read_version_meta(newest)
                    fc = int(n_meta.get("file_count") or 0)
                    tb = int(n_meta.get("total_bytes") or 0)
                    if fc == 0 and tb == 0:
                        fc, tb = _dir_size_and_count(newest)
                    replacement = {
                        "target_root": t_root_str,
                        "last_hash": str(n_meta.get("content_hash") or ""),
                        "last_version_name": newest.name,
                        "last_version_path": str(newest),
                        "last_backup_at": str(n_meta.get("created_at") or newest.name),
                        "file_count": fc,
                        "total_bytes": tb,
                    }
                self.state_store.sync_target_state_after_delete(
                    resolved_game_id,
                    t_root_str,
                    str(vdir),
                    replacement=replacement,
                )

        self.state_store.save()
        return True, deleted_count, t("msg_version_deleted", ver=version.version_name, count=deleted_count)

    def count_versions_per_target(self, game: GameEntry) -> dict[str, int]:
        """Return number of stored versions for `game` on each configured target."""
        safe_game_name = sanitize_folder_name(game.name)
        counts: dict[str, int] = {}
        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root):
                counts[target_root_str] = -1
            else:
                counts[target_root_str] = len(_list_version_dirs(target_root / safe_game_name))
        return counts

    def count_versions_detail_per_target(self, game: GameEntry) -> dict[str, tuple[int, int]]:
        """Return (total_versions, pinned_versions) per target, or (-1, 0) if drive unavailable."""
        safe_game_name = sanitize_folder_name(game.name)
        details: dict[str, tuple[int, int]] = {}
        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root):
                details[target_root_str] = (-1, 0)
            else:
                vdirs = _list_version_dirs(target_root / safe_game_name)
                pinned_cnt = sum(1 for vd in vdirs if _is_version_pinned(vd))
                details[target_root_str] = (len(vdirs), pinned_cnt)
        return details

    def get_total_backup_usage(self) -> dict[str, int]:
        """Return true physical backup bytes stored on each target root (deduplicating NTFS hardlinks)."""
        usage: dict[str, int] = {}
        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root) or not target_root.exists():
                usage[target_root_str] = 0
                continue
            total = 0
            seen_hardlink_inodes: set[tuple[int, int]] = set()
            try:
                for root, _, filenames in os.walk(win_walk_root(target_root)):
                    for fname in filenames:
                        try:
                            st = os.stat(win_long_path(Path(root) / fname))
                            if st.st_nlink > 1 and st.st_ino:
                                inode_key = (st.st_dev, st.st_ino)
                                if inode_key in seen_hardlink_inodes:
                                    continue
                                seen_hardlink_inodes.add(inode_key)
                            total += st.st_size
                        except OSError:
                            pass
            except OSError:
                pass
            usage[target_root_str] = total
        return usage

    def restore_version(
        self,
        version: VersionInfo,
        *,
        create_safety_backup: bool = True,
        clean_restore: bool = False,
        adapt_paths: bool = True,
        roots_override: dict[str, Path] | None = None,
    ) -> RestoreResult:
        """Restore a backup version back to its original (or PC-adapted portable) save path(s)."""
        try:
            with BackupLock(self.state_store.data_dir):
                return self._restore_version_locked(
                    version,
                    create_safety_backup=create_safety_backup,
                    clean_restore=clean_restore,
                    adapt_paths=adapt_paths,
                    roots_override=roots_override,
                )
        except BackupLockError as exc:
            return RestoreResult(success=False, message=str(exc))

    def _restore_version_locked(
        self,
        version: VersionInfo,
        *,
        create_safety_backup: bool = True,
        clean_restore: bool = False,
        adapt_paths: bool = True,
        roots_override: dict[str, Path] | None = None,
    ) -> RestoreResult:
        ver_dir = Path(version.version_path)
        if not _lp_exists(ver_dir):
            return RestoreResult(
                success=False,
                message=t("err_restore_missing_dir", path=ver_dir),
            )

        mappings = version.source_mappings
        if not mappings:
            return RestoreResult(
                success=False,
                message=t("err_restore_no_meta"),
            )

        resolved_entries = resolve_restore_mappings(
            version,
            adapt_paths=adapt_paths,
            roots_override=roots_override,
        )
        for _, target_path, _ in resolved_entries:
            if paths_overlap(target_path, ver_dir):
                return RestoreResult(
                    success=False,
                    message=t("err_paths_overlap", target=str(target_path)),
                )

        # Pre-validate that every mapped backup subfolder/file exists and is readable BEFORE touching live saves
        files_to_restore = 0
        for entry, orig_path, _ in resolved_entries:
            subdir = entry["subdir"]
            is_file = bool(entry.get("is_file", False))
            backup_sub = ver_dir / subdir
            if not _lp_exists(backup_sub) or not _lp_is_dir(backup_sub):
                return RestoreResult(
                    success=False,
                    message=t("err_restore_missing_source_sub", path=str(backup_sub)),
                )
            if is_file:
                src_file = backup_sub / orig_path.name
                if not _lp_exists(src_file) or not _lp_is_file(src_file):
                    return RestoreResult(
                        success=False,
                        message=t("err_restore_missing_source_sub", path=str(src_file)),
                    )
                try:
                    with open(win_long_path(src_file), "rb"):
                        pass
                except OSError as exc:
                    return RestoreResult(
                        success=False,
                        message=t("err_restore_missing_source_sub", path=f"{src_file} ({exc})"),
                    )
                files_to_restore += 1
            else:
                for root, _, filenames in os.walk(win_walk_root(backup_sub)):
                    for fname in filenames:
                        src_f = Path(root) / fname
                        try:
                            with open(str(src_f), "rb"):
                                pass
                        except OSError as exc:
                            return RestoreResult(
                                success=False,
                                message=t("err_restore_missing_source_sub", path=f"{src_f} ({exc})"),
                            )
                        files_to_restore += 1

        if files_to_restore == 0:
            return RestoreResult(
                success=False,
                message=t("err_restore_empty"),
            )

        safety_path_str: str | None = None
        if create_safety_backup:
            ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            safety_dir = _pick_unique_child_dir(ver_dir.parent, f"{PRE_RESTORE_PREFIX}{ts}")
            try:
                copied_any = False
                for entry, orig_path, _ in resolved_entries:
                    subdir = entry["subdir"]
                    if not _lp_exists(orig_path):
                        continue
                    if _lp_is_file(orig_path):
                        _copy_file_readonly_safe(
                            orig_path,
                            safety_dir / subdir / orig_path.name,
                            retry_delay=self.retry_delay,
                        )
                        copied_any = True
                    elif _lp_is_dir(orig_path):
                        walk_orig = win_walk_root(orig_path)
                        walk_orig_p = Path(walk_orig)
                        for root, _, filenames in os.walk(walk_orig):
                            root_p = Path(root)
                            rel_root = root_p.relative_to(walk_orig_p)
                            for fname in filenames:
                                src_f = root_p / fname
                                dst_f = safety_dir / subdir / rel_root / fname
                                _copy_file_readonly_safe(src_f, dst_f, retry_delay=self.retry_delay)
                                copied_any = True
                if copied_any:
                    safety_path_str = str(safety_dir)
                    self.logger.info(
                        "[%s] Pre-restore safety snapshot saved: %s",
                        version.game_name,
                        safety_dir,
                    )
            except Exception as exc:
                if safety_dir.exists():
                    try:
                        remove_tree_safe(safety_dir)
                    except OSError:
                        pass
                return RestoreResult(
                    success=False,
                    message=t("err_restore_safety_failed", err=exc),
                )

        restored_files = 0
        restored_paths: list[str] = []
        try:
            for entry, orig_path, _ in resolved_entries:
                subdir = entry["subdir"]
                is_file = bool(entry.get("is_file", False))
                backup_sub = ver_dir / subdir
                if not _lp_exists(backup_sub):
                    continue

                if is_file:
                    src_file = backup_sub / orig_path.name
                    _copy_file_readonly_safe(src_file, orig_path, retry_delay=self.retry_delay)
                    restored_files += 1
                    restored_paths.append(str(orig_path))
                else:
                    if clean_restore and _lp_exists(orig_path):
                        for child in list(Path(win_walk_root(orig_path)).iterdir()):
                            if child.is_dir():
                                remove_tree_safe(child)
                            else:
                                try:
                                    os.chmod(win_long_path(child), stat.S_IWRITE)
                                except OSError:
                                    pass
                                os.unlink(win_long_path(child))
                    os.makedirs(win_walk_root(orig_path), exist_ok=True)
                    walk_sub = win_walk_root(backup_sub)
                    walk_sub_p = Path(walk_sub)
                    for root, _, filenames in os.walk(walk_sub):
                        root_p = Path(root)
                        rel_root = root_p.relative_to(walk_sub_p)
                        for fname in filenames:
                            src_f = root_p / fname
                            dst_f = orig_path / rel_root / fname
                            _copy_file_readonly_safe(src_f, dst_f, retry_delay=self.retry_delay)
                            restored_files += 1
                    restored_paths.append(str(orig_path))
        except Exception as exc:
            msg = t("err_restore_failed", err=exc)
            if safety_path_str:
                msg += t("msg_restore_safety_suffix", path=safety_path_str)
            self.logger.error("[%s] %s", version.game_name, msg)
            return RestoreResult(
                success=False,
                restored_files=restored_files,
                safety_backup_path=safety_path_str,
                restored_paths=restored_paths,
                message=msg,
            )

        mode_txt = t("msg_restore_clean_suffix") if clean_restore else ""
        msg = t("msg_restore_ok", files=restored_files, mode=mode_txt)
        if safety_path_str:
            msg += t("msg_restore_safety_suffix", path=safety_path_str)
        self.logger.info("[%s] %s", version.game_name, msg)
        return RestoreResult(
            success=True,
            restored_files=restored_files,
            safety_backup_path=safety_path_str,
            restored_paths=restored_paths,
            message=msg,
        )

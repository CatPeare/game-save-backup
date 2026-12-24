"""Core game save backup, version retention, rename migration, and restore engine.

Guarantees:
- COPY ONLY: Source save files are never moved or deleted during backup.
- CROSS-PROCESS LOCKING: Prevents GUI and Windows Task Scheduler from colliding.
- ATOMIC STAGING: Backups are copied into `.staging_*` and renamed only after completion.
- SAFE PRUNING: Older versions beyond `max_versions` (default 5 = latest + 4 old)
  are deleted ONLY after the new version is safely in place.
- OVERLAP & SPACE GUARDS: Prevents infinite recursive copy and low-disk partial writes.
- PER-TARGET CHANGE TRACKING: Recovers missing drives automatically once reconnected.
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Callable
import uuid

from .config import (
    BackupLock,
    BackupLockError,
    StateStore,
    format_bytes,
    sanitize_folder_name,
    win_long_path,
)
from .hasher import SourceSnapshot, scan_sources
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
            raise PermissionError(
                f"Dosya şu an başka bir program (oyun) tarafından kullanılıyor olabilir: {src.name}"
            ) from exc


def paths_overlap(path_a: Path | str, path_b: Path | str) -> bool:
    """Return True if path_a and path_b are equal or one is nested inside the other."""
    try:
        a = Path(os.path.normcase(os.path.normpath(os.path.abspath(str(path_a)))))
        b = Path(os.path.normcase(os.path.normpath(os.path.abspath(str(path_b)))))
        return a == b or a.is_relative_to(b) or b.is_relative_to(a)
    except (ValueError, OSError):
        return False


def _rename_dir_with_retry(src: Path, dst: Path, *, retries: int = 3) -> None:
    """Atomically rename a directory with brief retries against transient Windows Defender locks."""
    delays = (0.2, 0.5, 1.0)
    for attempt in range(retries + 1):
        try:
            os.replace(src, dst)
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
    if not game_dir.exists():
        return
    now = time.time()
    try:
        for child in game_dir.iterdir():
            if child.is_dir() and child.name.startswith(STAGING_PREFIX):
                try:
                    age = now - child.stat().st_mtime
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
    if not game_dir.exists():
        return []
    versions: list[Path] = []
    try:
        for child in game_dir.iterdir():
            if not child.is_dir():
                continue
            name = child.name
            if name.startswith(STAGING_PREFIX) or name.startswith(PRE_RESTORE_PREFIX):
                continue
            if VERSION_DIR_RE.match(name) or (child / META_FILENAME).exists():
                versions.append(child)
    except OSError:
        return []
    versions.sort(key=lambda p: _version_sort_key(p.name), reverse=True)
    return versions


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
    for root, _, filenames in os.walk(directory):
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


class BackupEngine:
    """Executes copy-only versioned backups, rename migrations, and safe restores."""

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
        if not last_path.exists() or not last_path.is_dir():
            return True, None
        # Ensure the stored version actually belongs to the game's current sanitized folder name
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
    ) -> tuple[bool, str]:
        """Migrate existing backup folder(s) and state paths when a game is renamed."""
        old_safe = sanitize_folder_name(old_name)
        new_safe = sanitize_folder_name(new_name)
        if old_safe.lower() == new_safe.lower():
            for target_root_str in self.config.backup_targets:
                self.state_store.update_game_rename(
                    game_id, new_name, target_root_str, Path(target_root_str) / new_safe
                )
            self.state_store.save()
            return True, ""

        conflicts: list[str] = []
        moved: list[str] = []
        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root):
                continue
            old_dir = target_root / old_safe
            new_dir = target_root / new_safe
            if not old_dir.exists():
                continue
            if new_dir.exists():
                conflicts.append(str(new_dir))
                continue
            try:
                _rename_dir_with_retry(old_dir, new_dir)
                self.state_store.update_game_rename(game_id, new_name, target_root_str, new_dir)
                moved.append(str(new_dir))
                self.logger.info("Yedek klasörü taşındı: %s -> %s", old_dir, new_dir)
            except OSError as exc:
                conflicts.append(f"{old_dir} ({exc})")

        self.state_store.save()
        if conflicts:
            return (
                False,
                "Bazı hedeflerde eski yedek klasörü taşınamadı (aynı isimde klasör mevcut veya kilitli): "
                + ", ".join(conflicts),
            )
        if moved:
            return True, f"Mevcut yedek klasörleri '{new_safe}' adına taşındı."
        return True, ""

    def backup_game(
        self,
        game: GameEntry,
        *,
        force: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> GameBackupResult:
        """Scan a game's save folder(s) and copy to all configured targets if changed."""
        if progress_cb:
            progress_cb(f"{game.name}: taranıyor...")

        excludes = self._merged_excludes(game)
        try:
            snapshot: SourceSnapshot = scan_sources(
                game.source_paths,
                excludes,
                retry_delay=self.retry_delay,
            )
        except Exception as exc:
            msg = f"Kaynak dosyalar okunamadı: {exc}"
            self.logger.error("[%s] %s", game.name, msg)
            outcomes = [
                TargetBackupOutcome(target_root=t, status="error", message=msg)
                for t in self.config.backup_targets
            ]
            return GameBackupResult(game_id=game.id, game_name=game.name, outcomes=outcomes)

        if not snapshot.existing_sources:
            msg = "Kaynak save klasörü bulunamadı."
            self.logger.warning("[%s] %s (%s)", game.name, msg, game.source_paths)
            outcomes = [
                TargetBackupOutcome(
                    target_root=t,
                    status="skipped_missing_source",
                    message=msg,
                )
                for t in self.config.backup_targets
            ]
            return GameBackupResult(game_id=game.id, game_name=game.name, outcomes=outcomes)

        if snapshot.file_count == 0:
            msg = "Kaynak klasörde yedeklenecek dosya yok."
            self.logger.info("[%s] %s", game.name, msg)
            outcomes = [
                TargetBackupOutcome(
                    target_root=t,
                    status="skipped_empty",
                    message=msg,
                )
                for t in self.config.backup_targets
            ]
            return GameBackupResult(game_id=game.id, game_name=game.name, outcomes=outcomes)

        now_dt = datetime.now()
        base_timestamp = now_dt.strftime("%Y-%m-%d_%H-%M-%S")
        created_iso = now_dt.isoformat(timespec="seconds")
        safe_game_name = sanitize_folder_name(game.name)
        source_mappings = _assign_source_subdirs(snapshot.existing_sources)

        outcomes: list[TargetBackupOutcome] = []

        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)

            # Overlap guard: prevent infinite recursive copy when source & target are nested
            if any(paths_overlap(src, target_root) for src in snapshot.existing_sources):
                msg = (
                    f"Kaynak ve hedef klasör iç içe olamaz (sonsuz kopyalama koruması): {target_root_str}"
                )
                self.logger.error("[%s] %s", game.name, msg)
                outcomes.append(
                    TargetBackupOutcome(target_root=target_root_str, status="error", message=msg)
                )
                continue

            if not _is_target_drive_available(target_root):
                msg = f"Hedef disk erişilemiyor: {target_root_str}"
                self.logger.error("[%s] %s", game.name, msg)
                outcomes.append(
                    TargetBackupOutcome(
                        target_root=target_root_str,
                        status="error",
                        message=msg,
                    )
                )
                continue

            if not force:
                needed, existing_ver = self._needs_backup_for_target(
                    game, target_root_str, snapshot.digest
                )
                if not needed:
                    outcomes.append(
                        TargetBackupOutcome(
                            target_root=target_root_str,
                            status="unchanged",
                            version_name=existing_ver,
                            file_count=snapshot.file_count,
                            total_bytes=snapshot.total_bytes,
                            message="Değişiklik yok, mevcut yedek güncel.",
                        )
                    )
                    continue

            # Low disk space protection
            has_space, free_bytes = _check_free_space(
                target_root, snapshot.total_bytes, self.config.min_free_space_mb
            )
            if not has_space:
                msg = (
                    f"Hedef diskte yeterli boş alan yok ({target_root_str}): "
                    f"Boş {format_bytes(free_bytes)}, gerekli {format_bytes(snapshot.total_bytes)} "
                    f"+ {self.config.min_free_space_mb} MB güvenlik payı."
                )
                self.logger.error("[%s] %s", game.name, msg)
                outcomes.append(
                    TargetBackupOutcome(target_root=target_root_str, status="error", message=msg)
                )
                continue

            if progress_cb:
                progress_cb(f"{game.name}: {target_root_str} hedefine kopyalanıyor...")

            game_dir = target_root / safe_game_name
            staging_dir = game_dir / f"{STAGING_PREFIX}{base_timestamp}_{uuid.uuid4().hex[:6]}"

            try:
                game_dir.mkdir(parents=True, exist_ok=True)
                _cleanup_stale_staging(game_dir)
                staging_dir.mkdir(parents=True, exist_ok=False)

                for sf in snapshot.files:
                    _, subdir_name = source_mappings[sf.source_index]
                    dest_file = staging_dir / subdir_name / sf.rel_path
                    _copy_file_readonly_safe(sf.abs_path, dest_file, retry_delay=self.retry_delay)

                meta_payload = {
                    "game_id": game.id,
                    "game_name": game.name,
                    "created_at": created_iso,
                    "content_hash": snapshot.digest,
                    "file_count": snapshot.file_count,
                    "total_bytes": snapshot.total_bytes,
                    "source_mappings": [
                        {
                            "source": str(src_path),
                            "subdir": subdir_name,
                            "is_file": src_path.is_file(),
                        }
                        for src_path, subdir_name in source_mappings
                    ],
                }
                (staging_dir / META_FILENAME).write_text(
                    json.dumps(meta_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                version_name = _pick_version_name(game_dir, base_timestamp)
                final_dir = game_dir / version_name
                _rename_dir_with_retry(staging_dir, final_dir)

                # Prune old versions ONLY AFTER the new version is safely committed
                pruned: list[str] = []
                all_versions = _list_version_dirs(game_dir)
                max_keep = self.config.max_versions
                if len(all_versions) > max_keep:
                    for old_dir in all_versions[max_keep:]:
                        try:
                            remove_tree_safe(old_dir)
                            pruned.append(old_dir.name)
                        except OSError as prune_err:
                            self.logger.warning(
                                "[%s] Eski sürüm silinemedi (%s): %s",
                                game.name,
                                old_dir,
                                prune_err,
                            )

                self.state_store.set_target_state(
                    game.id,
                    game.name,
                    target_root_str,
                    content_hash=snapshot.digest,
                    version_name=version_name,
                    version_path=str(final_dir),
                    backed_up_at=created_iso,
                    file_count=snapshot.file_count,
                    total_bytes=snapshot.total_bytes,
                )

                msg = (
                    f"Yedeklendi: {version_name} "
                    f"({snapshot.file_count} dosya, {format_bytes(snapshot.total_bytes)})"
                )
                if pruned:
                    msg += f" | {len(pruned)} eski sürüm temizlendi"
                self.logger.info("[%s] [%s] %s", game.name, target_root_str, msg)

                outcomes.append(
                    TargetBackupOutcome(
                        target_root=target_root_str,
                        status="backed_up",
                        version_name=version_name,
                        version_path=str(final_dir),
                        pruned_versions=pruned,
                        file_count=snapshot.file_count,
                        total_bytes=snapshot.total_bytes,
                        message=msg,
                    )
                )
            except Exception as exc:
                if staging_dir.exists():
                    try:
                        remove_tree_safe(staging_dir)
                    except OSError:
                        pass
                msg = f"Kopyalama hatası ({target_root_str}): {exc}"
                self.logger.error("[%s] %s", game.name, msg)
                outcomes.append(
                    TargetBackupOutcome(
                        target_root=target_root_str,
                        status="error",
                        message=msg,
                    )
                )

        self.state_store.save()
        return GameBackupResult(
            game_id=game.id,
            game_name=game.name,
            content_hash=snapshot.digest,
            file_count=snapshot.file_count,
            total_bytes=snapshot.total_bytes,
            outcomes=outcomes,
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
                    progress_cb(f"[{idx}/{len(selected)}] {game.name} kontrol ediliyor...")
                results.append(self.backup_game(game, force=force, progress_cb=progress_cb))

            backed_up_count = sum(1 for r in results if r.any_backed_up)
            unchanged_count = sum(1 for r in results if r.all_unchanged)
            error_count = sum(1 for r in results if r.any_error)
            summary = (
                f"{backed_up_count} yedeklendi, "
                f"{unchanged_count} değişiklik yok, "
                f"{error_count} hata"
            )
            self.state_store.set_last_run(datetime.now().isoformat(timespec="seconds"), summary)
            self.state_store.save()
            self.logger.info("Yedekleme turu tamamlandı: %s", summary)
            return results

    def list_versions(self, game: GameEntry) -> list[VersionInfo]:
        """Inspect all configured backup targets and list available versions for a game."""
        safe_game_name = sanitize_folder_name(game.name)
        versions: list[VersionInfo] = []

        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root):
                continue
            game_dir = target_root / safe_game_name
            for ver_dir in _list_version_dirs(game_dir):
                meta_path = ver_dir / META_FILENAME
                created_at = ver_dir.name
                content_hash = ""
                file_count = 0
                total_bytes = 0
                source_mappings: list[dict[str, str]] = []

                if meta_path.exists():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        created_at = str(meta.get("created_at") or ver_dir.name)
                        content_hash = str(meta.get("content_hash") or "")
                        file_count = int(meta.get("file_count") or 0)
                        total_bytes = int(meta.get("total_bytes") or 0)
                        raw_map = meta.get("source_mappings") or []
                        if isinstance(raw_map, list):
                            source_mappings = raw_map
                    except Exception:
                        pass

                if file_count == 0 and total_bytes == 0:
                    file_count, total_bytes = _dir_size_and_count(ver_dir)

                versions.append(
                    VersionInfo(
                        game_name=game.name,
                        target_root=target_root_str,
                        version_name=ver_dir.name,
                        version_path=str(ver_dir),
                        created_at=created_at,
                        content_hash=content_hash,
                        file_count=file_count,
                        total_bytes=total_bytes,
                        source_mappings=source_mappings,
                    )
                )

        versions.sort(key=lambda v: (_version_sort_key(v.version_name), v.target_root), reverse=True)
        return versions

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

    def get_total_backup_usage(self) -> dict[str, int]:
        """Return total backup bytes stored on each configured target root."""
        usage: dict[str, int] = {}
        for target_root_str in self.config.backup_targets:
            target_root = Path(target_root_str)
            if not _is_target_drive_available(target_root) or not target_root.exists():
                usage[target_root_str] = 0
                continue
            total = 0
            try:
                for root, _, filenames in os.walk(target_root):
                    for fname in filenames:
                        try:
                            total += os.stat(win_long_path(Path(root) / fname)).st_size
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
    ) -> RestoreResult:
        """Restore a backup version back to its original save path(s).

        When `create_safety_backup` is True, the current contents of the game's
        original save path(s) are first copied into a unique `_pre_restore_<timestamp>`
        folder next to the backup versions so the operation is always reversible.

        When `clean_restore` is True, existing files inside the original directory
        are cleared after the safety backup succeeds so newer corrupted files do
        not remain mixed into the restored state.
        """
        try:
            with BackupLock(self.state_store.data_dir):
                return self._restore_version_locked(
                    version,
                    create_safety_backup=create_safety_backup,
                    clean_restore=clean_restore,
                )
        except BackupLockError as exc:
            return RestoreResult(success=False, message=str(exc))

    def _restore_version_locked(
        self,
        version: VersionInfo,
        *,
        create_safety_backup: bool = True,
        clean_restore: bool = False,
    ) -> RestoreResult:
        ver_dir = Path(version.version_path)
        if not ver_dir.exists():
            return RestoreResult(
                success=False,
                message=f"Yedek klasörü bulunamadı: {ver_dir}",
            )

        mappings = version.source_mappings
        if not mappings:
            return RestoreResult(
                success=False,
                message="Bu yedek sürümünde kaynak yol bilgisi (_backup_meta.json) bulunamadı.",
            )

        safety_path_str: str | None = None
        if create_safety_backup:
            ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            safety_dir = _pick_unique_child_dir(ver_dir.parent, f"{PRE_RESTORE_PREFIX}{ts}")
            try:
                copied_any = False
                for entry in mappings:
                    orig_path = Path(entry["source"])
                    subdir = entry["subdir"]
                    if not orig_path.exists():
                        continue
                    if orig_path.is_file():
                        _copy_file_readonly_safe(
                            orig_path,
                            safety_dir / subdir / orig_path.name,
                            retry_delay=self.retry_delay,
                        )
                        copied_any = True
                    elif orig_path.is_dir():
                        for root, _, filenames in os.walk(orig_path):
                            root_p = Path(root)
                            rel_root = root_p.relative_to(orig_path)
                            for fname in filenames:
                                src_f = root_p / fname
                                dst_f = safety_dir / subdir / rel_root / fname
                                _copy_file_readonly_safe(src_f, dst_f, retry_delay=self.retry_delay)
                                copied_any = True
                if copied_any:
                    safety_path_str = str(safety_dir)
                    self.logger.info(
                        "[%s] Geri yükleme öncesi güvenlik kopyası alındı: %s",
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
                    message=f"Güvenlik kopyası alınırken hata oluştu, geri yükleme iptal edildi: {exc}",
                )

        restored_files = 0
        restored_paths: list[str] = []
        try:
            for entry in mappings:
                orig_path = Path(entry["source"])
                subdir = entry["subdir"]
                is_file = bool(entry.get("is_file", False))
                backup_sub = ver_dir / subdir
                if not backup_sub.exists():
                    continue

                if is_file:
                    src_file = backup_sub / orig_path.name
                    if src_file.exists():
                        _copy_file_readonly_safe(src_file, orig_path, retry_delay=self.retry_delay)
                        restored_files += 1
                        restored_paths.append(str(orig_path))
                else:
                    if clean_restore and orig_path.exists():
                        for child in list(orig_path.iterdir()):
                            if child.is_dir():
                                remove_tree_safe(child)
                            else:
                                try:
                                    os.chmod(win_long_path(child), stat.S_IWRITE)
                                except OSError:
                                    pass
                                os.unlink(win_long_path(child))
                    orig_path.mkdir(parents=True, exist_ok=True)
                    for root, _, filenames in os.walk(backup_sub):
                        root_p = Path(root)
                        rel_root = root_p.relative_to(backup_sub)
                        for fname in filenames:
                            src_f = root_p / fname
                            dst_f = orig_path / rel_root / fname
                            _copy_file_readonly_safe(src_f, dst_f, retry_delay=self.retry_delay)
                            restored_files += 1
                    restored_paths.append(str(orig_path))
        except Exception as exc:
            msg = f"Geri yükleme sırasında hata oluştu: {exc}"
            self.logger.error("[%s] %s", version.game_name, msg)
            return RestoreResult(
                success=False,
                restored_files=restored_files,
                safety_backup_path=safety_path_str,
                restored_paths=restored_paths,
                message=msg,
            )

        mode_txt = " (temiz geri yükleme)" if clean_restore else ""
        msg = f"{restored_files} dosya başarıyla geri yüklendi{mode_txt}."
        if safety_path_str:
            msg += f" Önceki halin kopyası: {safety_path_str}"
        self.logger.info("[%s] %s", version.game_name, msg)
        return RestoreResult(
            success=True,
            restored_files=restored_files,
            safety_backup_path=safety_path_str,
            restored_paths=restored_paths,
            message=msg,
        )

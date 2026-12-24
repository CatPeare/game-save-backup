"""Data models for SaveGuard."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
import uuid


DEFAULT_BACKUP_TARGETS = [
    r"C:\GameSaveBackups",
    r"D:\GameSaveBackups",
]

DEFAULT_EXCLUDE_PATTERNS = [
    "*.tmp",
    "*.temp",
    "*.log",
    "*.dmp",
    "CrashDumps",
    "cache",
    "Cache",
    "ShaderCache",
    "GPUCache",
]


@dataclass
class GameEntry:
    """A configured game whose save folder(s) should be backed up."""

    name: str
    source_paths: list[str]
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    enabled: bool = True
    exclude_patterns: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "source_paths": list(self.source_paths),
            "enabled": self.enabled,
            "exclude_patterns": list(self.exclude_patterns),
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GameEntry":
        raw_paths = data.get("source_paths") or []
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            name=str(data.get("name", "")).strip(),
            source_paths=[str(p).strip() for p in raw_paths if str(p).strip()],
            enabled=bool(data.get("enabled", True)),
            exclude_patterns=[str(p) for p in data.get("exclude_patterns", []) if str(p).strip()],
            notes=str(data.get("notes", "")),
        )


@dataclass
class AppConfig:
    """Persistent application configuration."""

    backup_targets: list[str] = field(default_factory=lambda: list(DEFAULT_BACKUP_TARGETS))
    keep_old_versions: int = 4  # Latest + 4 older versions = 5 versions total
    startup_delay_minutes: int = 5
    repeat_interval_hours: int = 2  # 0 = startup only; >=1 = repeat every N hours while PC stays on
    size_warning_mb: int = 500
    min_free_space_mb: int = 500
    global_exclude_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_PATTERNS))
    ignored_scan_paths: list[str] = field(default_factory=list)
    show_notifications: bool = True
    silent_when_unchanged: bool = True
    use_hardlinks: bool = True
    appearance_mode: str = "dark"
    language: str = "en"
    games: list[GameEntry] = field(default_factory=list)

    @property
    def max_versions(self) -> int:
        """Total number of versions to retain per game per target (latest + old backups)."""
        return 1 + max(0, int(self.keep_old_versions))

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_targets": list(self.backup_targets),
            "keep_old_versions": int(self.keep_old_versions),
            "startup_delay_minutes": int(self.startup_delay_minutes),
            "repeat_interval_hours": int(self.repeat_interval_hours),
            "size_warning_mb": int(self.size_warning_mb),
            "min_free_space_mb": int(self.min_free_space_mb),
            "global_exclude_patterns": list(self.global_exclude_patterns),
            "ignored_scan_paths": list(self.ignored_scan_paths),
            "show_notifications": bool(self.show_notifications),
            "silent_when_unchanged": bool(self.silent_when_unchanged),
            "use_hardlinks": bool(self.use_hardlinks),
            "appearance_mode": self.appearance_mode,
            "language": self.language,
            "games": [g.to_dict() for g in self.games],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        targets = data.get("backup_targets")
        if not isinstance(targets, list) or not targets:
            targets = list(DEFAULT_BACKUP_TARGETS)
        excludes = data.get("global_exclude_patterns")
        if not isinstance(excludes, list):
            excludes = list(DEFAULT_EXCLUDE_PATTERNS)
        ignored_raw = data.get("ignored_scan_paths")
        if not isinstance(ignored_raw, list):
            ignored_raw = []
        games_raw = data.get("games") or []
        games = [GameEntry.from_dict(g) for g in games_raw if isinstance(g, dict)]
        return cls(
            backup_targets=[str(t).strip() for t in targets if str(t).strip()],
            keep_old_versions=max(0, int(data.get("keep_old_versions", 4))),
            startup_delay_minutes=max(1, int(data.get("startup_delay_minutes", 5))),
            repeat_interval_hours=max(0, int(data.get("repeat_interval_hours", 2))),
            size_warning_mb=max(1, int(data.get("size_warning_mb", 500))),
            min_free_space_mb=max(0, int(data.get("min_free_space_mb", 500))),
            global_exclude_patterns=[str(p) for p in excludes if str(p).strip()],
            ignored_scan_paths=[str(p).strip() for p in ignored_raw if str(p).strip()],
            show_notifications=bool(data.get("show_notifications", True)),
            silent_when_unchanged=bool(data.get("silent_when_unchanged", True)),
            use_hardlinks=bool(data.get("use_hardlinks", True)),
            appearance_mode=str(data.get("appearance_mode", "dark")),
            language=str(data.get("language", "en")).strip().lower() if str(data.get("language", "en")).strip().lower() in ("en", "tr") else "en",
            games=games,
        )


@dataclass
class TargetBackupOutcome:
    """Result of backing up a single game to a single destination root."""

    target_root: str
    status: str  # "backed_up", "unchanged", "skipped_missing_source", "skipped_empty", "error"
    version_name: str | None = None
    version_path: str | None = None
    pruned_versions: list[str] = field(default_factory=list)
    file_count: int = 0
    total_bytes: int = 0
    hardlinked_count: int = 0
    copied_bytes: int = 0
    message: str = ""


@dataclass
class GameBackupResult:
    """Aggregated backup result for one game across all configured targets."""

    game_id: str
    game_name: str
    content_hash: str | None = None
    file_count: int = 0
    total_bytes: int = 0
    outcomes: list[TargetBackupOutcome] = field(default_factory=list)

    @property
    def any_backed_up(self) -> bool:
        return any(o.status == "backed_up" for o in self.outcomes)

    @property
    def any_error(self) -> bool:
        return any(o.status == "error" for o in self.outcomes)

    @property
    def all_unchanged(self) -> bool:
        return bool(self.outcomes) and all(o.status == "unchanged" for o in self.outcomes)


@dataclass
class VersionInfo:
    """Metadata describing a stored backup version on disk."""

    game_name: str
    target_root: str
    version_name: str
    version_path: str
    created_at: str
    content_hash: str
    file_count: int
    total_bytes: int
    source_mappings: list[dict[str, str]] = field(default_factory=list)
    pinned: bool = False
    note: str = ""
    added_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    unchanged_count: int = 0
    is_initial: bool = False
    has_diff: bool = False


@dataclass
class RestoreResult:
    """Result of restoring a backup version back to original save path(s)."""

    success: bool
    restored_files: int = 0
    safety_backup_path: str | None = None
    restored_paths: list[str] = field(default_factory=list)
    message: str = ""


@dataclass
class ScanCandidate:
    """A potential game save folder found by the auto-scanner."""

    name: str
    path: str
    category: str
    file_count: int
    total_bytes: int
    last_modified: float
    already_added: bool = False
    is_large: bool = False
    ignored: bool = False
    likely_online: bool = False

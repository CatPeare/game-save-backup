"""Configuration, state persistence, locking, logging, and Windows path helpers."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
from typing import Any
import uuid

from .models import AppConfig


if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"

_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class BackupLockError(RuntimeError):
    """Raised when another SaveGuard backup process already holds the lock."""


def sanitize_folder_name(name: str) -> str:
    """Convert an arbitrary game name into a safe Windows directory name."""
    cleaned = _INVALID_WIN_CHARS_RE.sub("_", name.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "Oyun"
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_Game"
    return cleaned[:120]


def win_long_path(path: Path | str) -> str:
    """Prefix long Windows paths (>=240 chars) with extended-length prefix to bypass MAX_PATH."""
    path_str = os.path.abspath(str(path))
    if os.name != "nt" or len(path_str) < 240:
        return path_str
    if path_str.startswith("\\\\?\\"):
        return path_str
    if path_str.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path_str.lstrip("\\")
    return "\\\\?\\" + path_str


def format_bytes(num_bytes: int) -> str:
    """Format byte count into a human-readable string."""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically using a unique per-process temp file so concurrent runs never collide."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def normalize_target_key(target_root: str) -> str:
    """Normalize a target directory path for consistent state dictionary lookups."""
    return os.path.normcase(os.path.normpath(os.path.abspath(target_root)))


class BackupLock:
    """Cross-process non-blocking file lock preventing simultaneous GUI + Task Scheduler writes."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.lock_path = self.data_dir / "backup.lock"
        self._fh = None

    def acquire(self) -> bool:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh = fh
            return True
        except OSError:
            fh.close()
            return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def __enter__(self) -> "BackupLock":
        if not self.acquire():
            raise BackupLockError("Başka bir SaveGuard yedekleme işlemi şu an çalışıyor.")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class ConfigManager:
    """Loads and saves AppConfig from data/config.json."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.config_path = self.data_dir / "config.json"

    def load(self) -> AppConfig:
        if not self.config_path.exists():
            cfg = AppConfig()
            self.save(cfg)
            return cfg
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return AppConfig.from_dict(raw)
        except Exception:
            pass
        return AppConfig()

    def save(self, config: AppConfig) -> None:
        atomic_write_json(self.config_path, config.to_dict())


class StateStore:
    """Tracks per-game, per-target backup hashes and recent run metadata."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.state_path = self.data_dir / "state.json"
        self._data: dict[str, Any] = self._load_raw()

    def _load_raw(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"games": {}, "last_run_at": None, "last_summary": ""}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("games", {})
                return raw
        except Exception:
            pass
        return {"games": {}, "last_run_at": None, "last_summary": ""}

    def reload(self) -> None:
        self._data = self._load_raw()

    def save(self) -> None:
        atomic_write_json(self.state_path, self._data)

    def get_target_state(self, game_id: str, target_root: str) -> dict[str, Any] | None:
        games = self._data.get("games", {})
        game_rec = games.get(game_id)
        if not isinstance(game_rec, dict):
            return None
        targets = game_rec.get("targets", {})
        key = normalize_target_key(target_root)
        entry = targets.get(key)
        return entry if isinstance(entry, dict) else None

    def set_target_state(
        self,
        game_id: str,
        game_name: str,
        target_root: str,
        *,
        content_hash: str,
        version_name: str,
        version_path: str,
        backed_up_at: str,
        file_count: int,
        total_bytes: int,
    ) -> None:
        games = self._data.setdefault("games", {})
        game_rec = games.setdefault(game_id, {"name": game_name, "targets": {}})
        game_rec["name"] = game_name
        targets = game_rec.setdefault("targets", {})
        key = normalize_target_key(target_root)
        targets[key] = {
            "target_root": target_root,
            "last_hash": content_hash,
            "last_version_name": version_name,
            "last_version_path": version_path,
            "last_backup_at": backed_up_at,
            "file_count": file_count,
            "total_bytes": total_bytes,
        }

    def update_game_rename(
        self,
        game_id: str,
        new_name: str,
        target_root: str,
        new_game_dir: Path,
    ) -> None:
        """Update stored version path after a game's backup directory is renamed."""
        game_rec = self._data.get("games", {}).get(game_id)
        if not isinstance(game_rec, dict):
            return
        game_rec["name"] = new_name
        targets = game_rec.get("targets", {})
        key = normalize_target_key(target_root)
        entry = targets.get(key)
        if isinstance(entry, dict) and entry.get("last_version_name"):
            entry["last_version_path"] = str(new_game_dir / str(entry["last_version_name"]))

    def get_game_last_backup(self, game_id: str) -> str | None:
        game_rec = self._data.get("games", {}).get(game_id)
        if not isinstance(game_rec, dict):
            return None
        timestamps = [
            str(t.get("last_backup_at"))
            for t in game_rec.get("targets", {}).values()
            if isinstance(t, dict) and t.get("last_backup_at")
        ]
        return max(timestamps) if timestamps else None

    def remove_game(self, game_id: str) -> None:
        games = self._data.get("games", {})
        if game_id in games:
            del games[game_id]
            self.save()

    def set_last_run(self, timestamp_iso: str, summary: str) -> None:
        self._data["last_run_at"] = timestamp_iso
        self._data["last_summary"] = summary

    @property
    def last_run_at(self) -> str | None:
        val = self._data.get("last_run_at")
        return str(val) if val else None

    @property
    def last_summary(self) -> str:
        return str(self._data.get("last_summary") or "")


def setup_logger(data_dir: Path | None = None, name: str = "saveguard") -> logging.Logger:
    """Configure a rotating UTF-8 file logger for SaveGuard."""
    target_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / "saveguard.log"

    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    resolved_log = str(log_path.resolve())
    for h in logger.handlers:
        if isinstance(h, RotatingFileHandler) and str(Path(h.baseFilename).resolve()) == resolved_log:
            return logger

    handler = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


def clear_log_file(logger: logging.Logger, log_path: Path) -> None:
    """Safely truncate a rotating log file without leaving NUL-byte gaps on Windows."""
    resolved = str(log_path.resolve())
    matched_handlers: list[logging.FileHandler] = []
    for h in logger.handlers:
        if isinstance(h, logging.FileHandler):
            try:
                if str(Path(h.baseFilename).resolve()) == resolved:
                    matched_handlers.append(h)
            except OSError:
                continue

    for h in matched_handlers:
        h.acquire()
        try:
            h.flush()
            if h.stream is not None:
                h.stream.close()
                h.stream = None
        except OSError:
            pass

    try:
        if log_path.exists():
            log_path.write_text("", encoding="utf-8")
    finally:
        for h in matched_handlers:
            h.release()

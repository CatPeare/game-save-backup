"""Configuration, state persistence, locking, logging, and Windows path helpers."""

from __future__ import annotations

from datetime import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
from typing import Any
import uuid

from .i18n import t
from .models import AppConfig, GameEntry


if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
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
        cleaned = "Game"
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


def win_walk_root(path: Path | str) -> str:
    """Unconditionally apply Windows `\\\\?\\` prefix so `os.walk` descends into >260-char subdirs."""
    path_str = os.path.abspath(str(path))
    if os.name != "nt":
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
    """Write JSON atomically using a unique per-process temp file with brief Windows Defender retry."""
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    delays = (0.1, 0.3, 0.7)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        for attempt in range(len(delays) + 1):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if attempt < len(delays):
                    time.sleep(delays[attempt])
                    continue
                raise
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
            raise BackupLockError(t("err_lock_busy"))
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _preserve_corrupt_json(path: Path) -> Path | None:
    """Copy/move a corrupt JSON file to `<name>.corrupt.<timestamp>` so data is never lost silently."""
    try:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = path.with_name(f"{path.name}.corrupt.{stamp}")
        idx = 1
        while backup_path.exists():
            backup_path = path.with_name(f"{path.name}.corrupt.{stamp}_{idx}")
            idx += 1
        os.replace(path, backup_path)
        return backup_path
    except OSError:
        return None


class ConfigManager:
    """Loads and saves AppConfig from data/config.json."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.config_path = self.data_dir / "config.json"
        self.last_corrupt_backup: Path | None = None

    def load(self) -> AppConfig:
        self.last_corrupt_backup = None
        if not self.config_path.exists():
            cfg = AppConfig()
            self.save(cfg)
            return cfg
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return AppConfig.from_dict(raw)
        except Exception as exc:
            logging.getLogger("saveguard").error(
                "Corrupt config.json (%s); preserving backup before using defaults.",
                exc,
            )
        else:
            logging.getLogger("saveguard").error(
                "config.json root is not a JSON object; preserving backup before using defaults."
            )
        self.last_corrupt_backup = _preserve_corrupt_json(self.config_path)
        return AppConfig()

    def save(self, config: AppConfig) -> None:
        atomic_write_json(self.config_path, config.to_dict())


class StateStore:
    """Tracks per-game, per-target backup hashes and recent run metadata."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.state_path = self.data_dir / "state.json"
        self.last_corrupt_backup: Path | None = None
        self._data: dict[str, Any] = self._load_raw()

    def _load_raw(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"games": {}, "last_run_at": None, "last_summary": ""}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("games", {})
                return raw
        except Exception as exc:
            logging.getLogger("saveguard").error(
                "Corrupt state.json (%s); preserving backup before rebuilding state.",
                exc,
            )
        else:
            logging.getLogger("saveguard").error(
                "state.json root is not a JSON object; preserving backup before rebuilding state."
            )
        self.last_corrupt_backup = _preserve_corrupt_json(self.state_path)
        return {"games": {}, "last_run_at": None, "last_summary": ""}

    def reload(self) -> None:
        self._data = self._load_raw()

    def save(self) -> None:
        atomic_write_json(self.state_path, self._data)

    def get_cached_digest(self, game_id: str, stat_signature: str) -> str | None:
        """Return cached SHA-256 content digest if the game's file stat signature matches."""
        if not stat_signature:
            return None
        game_rec = self._data.get("games", {}).get(game_id)
        if not isinstance(game_rec, dict):
            return None
        if game_rec.get("last_stat_sig") == stat_signature:
            cached = game_rec.get("last_content_hash")
            if isinstance(cached, str) and cached:
                return cached
        return None

    def set_cached_digest(
        self,
        game_id: str,
        game_name: str,
        stat_signature: str,
        content_hash: str,
    ) -> None:
        """Store the latest stat signature and matching content SHA-256 for fast pre-checks."""
        if not stat_signature or not content_hash:
            return
        games = self._data.setdefault("games", {})
        game_rec = games.setdefault(game_id, {"name": game_name, "targets": {}})
        game_rec["name"] = game_name
        game_rec["last_stat_sig"] = stat_signature
        game_rec["last_content_hash"] = content_hash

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
        stat_signature: str = "",
    ) -> None:
        games = self._data.setdefault("games", {})
        game_rec = games.setdefault(game_id, {"name": game_name, "targets": {}})
        game_rec["name"] = game_name
        if stat_signature and content_hash:
            game_rec["last_stat_sig"] = stat_signature
            game_rec["last_content_hash"] = content_hash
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

    def get_game_last_stats(self, game_id: str) -> tuple[str | None, int | None, int | None]:
        """Return (latest_backup_iso, total_bytes, file_count) from cached state with 0 disk I/O."""
        game_rec = self._data.get("games", {}).get(game_id)
        if not isinstance(game_rec, dict):
            return None, None, None
        best_ts: str | None = None
        best_bytes: int | None = None
        best_files: int | None = None
        for rec in game_rec.get("targets", {}).values():
            if not isinstance(rec, dict):
                continue
            ts = str(rec.get("last_backup_at") or "")
            if ts and (best_ts is None or ts > best_ts):
                best_ts = ts
                if rec.get("total_bytes") is not None:
                    best_bytes = int(rec["total_bytes"])
                if rec.get("file_count") is not None:
                    best_files = int(rec["file_count"])
        return best_ts, best_bytes, best_files

    def sync_target_state_after_delete(
        self,
        game_id: str,
        target_root: str,
        deleted_version_path: str,
        replacement: dict[str, Any] | None = None,
    ) -> None:
        """Update or clear target state if the deleted version was the latest tracked version."""
        game_rec = self._data.get("games", {}).get(game_id)
        if not isinstance(game_rec, dict):
            return
        targets = game_rec.get("targets", {})
        key = normalize_target_key(target_root)
        entry = targets.get(key)
        if not isinstance(entry, dict):
            return
        stored_path = str(entry.get("last_version_path") or "")
        if not stored_path:
            return
        if os.path.normcase(os.path.normpath(stored_path)) != os.path.normcase(
            os.path.normpath(deleted_version_path)
        ):
            return
        if replacement is not None:
            targets[key] = replacement
        else:
            del targets[key]
        # Clear cached live-file stat signature so next backup verifies against updated target state
        game_rec.pop("last_stat_sig", None)
        game_rec.pop("last_content_hash", None)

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


PORTABLE_PROFILE_FORMAT = "saveguard_portable_profile"


def get_default_portable_roots() -> dict[str, Path]:
    """Resolve current PC's canonical folders for portable token substitution."""
    from .scanner import _KNOWN_FOLDER_GUIDS, _get_known_folder, find_steam_root

    home = Path.home()
    docs = _get_known_folder(_KNOWN_FOLDER_GUIDS["documents"]) or (home / "Documents")
    saved_games = _get_known_folder(_KNOWN_FOLDER_GUIDS["saved_games"]) or (home / "Saved Games")
    local = (
        _get_known_folder(_KNOWN_FOLDER_GUIDS["local"])
        or (Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else (home / "AppData" / "Local"))
    )
    locallow = _get_known_folder(_KNOWN_FOLDER_GUIDS["locallow"]) or (home / "AppData" / "LocalLow")
    roaming = (
        _get_known_folder(_KNOWN_FOLDER_GUIDS["roaming"])
        or (Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else (home / "AppData" / "Roaming"))
    )

    mapping: dict[str, Path] = {
        "%SAVEDGAMES%": saved_games,
        "%DOCUMENTS%": docs,
        "%LOCALLOW%": locallow,
        "%LOCALAPPDATA%": local,
        "%APPDATA%": roaming,
        "%USERPROFILE%": home,
    }
    steam = find_steam_root()
    if steam is not None:
        mapping["%STEAM%"] = steam
    return mapping


def portabilize_path(raw_path: str, roots_override: dict[str, Path] | None = None) -> str:
    """Convert an absolute machine-specific path into a `%TOKEN%\\...` portable template."""
    cleaned = raw_path.strip()
    if not cleaned:
        return cleaned
    # Already starts with a portable token
    if cleaned.startswith("%") and "%" in cleaned[1:]:
        return cleaned

    roots = roots_override if roots_override is not None else get_default_portable_roots()
    expanded = os.path.normpath(os.path.expandvars(os.path.expanduser(cleaned)))
    target_parts = Path(expanded).parts
    target_lower = [p.lower() for p in target_parts]

    # Sort tokens by longest path prefix first so %LOCALLOW% wins over %USERPROFILE%
    ordered_roots = sorted(
        roots.items(),
        key=lambda kv: len(Path(os.path.normpath(str(kv[1]))).parts),
        reverse=True,
    )
    for token, root_path in ordered_roots:
        root_norm = Path(os.path.normpath(str(root_path)))
        root_parts = root_norm.parts
        if not root_parts or len(target_parts) < len(root_parts):
            continue
        if target_lower[: len(root_parts)] == [p.lower() for p in root_parts]:
            rel_parts = target_parts[len(root_parts) :]
            return f"{token}\\" + "\\".join(rel_parts) if rel_parts else token

    return expanded


def expand_portable_path(portable_path: str, roots_override: dict[str, Path] | None = None) -> str:
    """Expand a `%TOKEN%\\...` portable path template into a local path on the current PC."""
    cleaned = portable_path.strip()
    if not cleaned:
        return cleaned

    roots = roots_override if roots_override is not None else get_default_portable_roots()
    normalized_sep = cleaned.replace("/", "\\")

    for token, root_path in roots.items():
        tok_low = token.lower()
        low = normalized_sep.lower()
        if low == tok_low:
            return os.path.normpath(str(root_path))
        if low.startswith(tok_low + "\\"):
            suffix = normalized_sep[len(token) + 1 :]
            candidate = Path(os.path.normpath(str(root_path))) / suffix
            if tok_low == "%steam%":
                candidate = _adapt_steam_userdata_id(Path(root_path), candidate)
            return os.path.normpath(str(candidate))

    return os.path.normpath(os.path.expandvars(os.path.expanduser(normalized_sep)))


_WIN_USER_PROFILE_RE = re.compile(r"^[A-Za-z]:\\Users\\([^\\]+)(?:\\(.*))?$", re.IGNORECASE)
_STEAM_USERDATA_RE = re.compile(r"^.+\\Steam\\(userdata\\.+)$", re.IGNORECASE)


def resolve_restore_target_path(
    mapping_entry: dict[str, Any],
    *,
    adapt_paths: bool = True,
    roots_override: dict[str, Path] | None = None,
) -> tuple[Path, bool]:
    """Resolve the local restore destination for a backup mapping, adapting across Windows users/PCs.

    Returns `(resolved_path, was_adapted)`.
    Handles both modern backups (`portable_source` token stored in `_backup_meta.json`) and
    legacy backups (only absolute `source` path like `C:\\Users\\OldUser\\...` stored).
    """
    raw_source = str(mapping_entry.get("source") or "").strip()
    orig_path = Path(os.path.normpath(raw_source)) if raw_source else Path(".")
    if not adapt_paths:
        return orig_path, False

    roots = roots_override if roots_override is not None else get_default_portable_roots()

    # 1. Explicit portable template recorded in _backup_meta.json
    portable_src = str(mapping_entry.get("portable_source") or "").strip()
    if portable_src and portable_src.startswith("%") and "%" in portable_src[1:]:
        expanded = Path(expand_portable_path(portable_src, roots_override=roots))
        was_adapted = os.path.normcase(os.path.normpath(str(expanded))) != os.path.normcase(
            os.path.normpath(str(orig_path))
        )
        return expanded, was_adapted

    # 2. Legacy backup fallback: detect C:\Users\<OldUser>\... when username differs from current PC
    norm_raw = raw_source.replace("/", "\\")
    m_user = _WIN_USER_PROFILE_RE.match(norm_raw)
    if m_user:
        old_user = m_user.group(1)
        rest = (m_user.group(2) or "").lstrip("\\")
        cur_home = Path(os.path.normpath(str(roots.get("%USERPROFILE%", Path.home()))))
        if old_user.lower() != cur_home.name.lower():
            rest_low = rest.lower()
            adapted: Path | None = None
            prefix_map = (
                ("onedrive\\documents\\", "%DOCUMENTS%"),
                ("onedrive\\belgeler\\", "%DOCUMENTS%"),
                ("documents\\", "%DOCUMENTS%"),
                ("belgeler\\", "%DOCUMENTS%"),
                ("saved games\\", "%SAVEDGAMES%"),
                ("appdata\\locallow\\", "%LOCALLOW%"),
                ("appdata\\local\\", "%LOCALAPPDATA%"),
                ("appdata\\roaming\\", "%APPDATA%"),
            )
            for prefix, tok in prefix_map:
                if rest_low.startswith(prefix) and tok in roots:
                    adapted = Path(os.path.normpath(str(roots[tok]))) / rest[len(prefix) :]
                    break
                if rest_low == prefix.rstrip("\\") and tok in roots:
                    adapted = Path(os.path.normpath(str(roots[tok])))
                    break
            if adapted is None:
                adapted = (cur_home / rest) if rest else cur_home
            adapted = Path(os.path.normpath(str(adapted)))
            was_adapted = os.path.normcase(str(adapted)) != os.path.normcase(os.path.normpath(str(orig_path)))
            return adapted, was_adapted

    # 3. Legacy Steam userdata path moved to a different Steam install root or Steam user
    m_steam = _STEAM_USERDATA_RE.match(norm_raw)
    if m_steam and "%STEAM%" in roots and not orig_path.exists():
        adapted = Path(expand_portable_path(f"%STEAM%\\{m_steam.group(1)}", roots_override=roots))
        was_adapted = os.path.normcase(str(adapted)) != os.path.normcase(os.path.normpath(str(orig_path)))
        return adapted, was_adapted

    return orig_path, False


def _adapt_steam_userdata_id(steam_root: Path, candidate: Path) -> Path:
    """If `<steam>/userdata/<old_id>/<appid>` is missing and this PC has a single Steam user, adapt `<id>`."""
    try:
        rel = candidate.relative_to(steam_root)
    except ValueError:
        return candidate
    parts = rel.parts
    if len(parts) >= 3 and parts[0].lower() == "userdata" and parts[1].isdigit():
        userdata_dir = steam_root / "userdata"
        if not (userdata_dir / parts[1]).exists() and userdata_dir.exists():
            try:
                user_dirs = [d for d in userdata_dir.iterdir() if d.is_dir() and d.name.isdigit()]
            except OSError:
                user_dirs = []
            if len(user_dirs) == 1:
                adapted = userdata_dir / user_dirs[0].name / Path(*parts[2:])
                if adapted.exists():
                    return adapted
    return candidate


def export_portable_profile(
    config: AppConfig,
    dest_path: Path | str,
    *,
    roots_override: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Export games, ignore list, and portable preferences using `%TOKEN%` path templates."""
    portable_games = []
    for g in config.games:
        portable_games.append(
            {
                "id": g.id,
                "name": g.name,
                "source_paths": [portabilize_path(sp, roots_override) for sp in g.source_paths],
                "enabled": g.enabled,
                "exclude_patterns": list(g.exclude_patterns),
                "notes": g.notes,
            }
        )

    payload: dict[str, Any] = {
        "format": PORTABLE_PROFILE_FORMAT,
        "format_version": 1,
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "settings": {
            "keep_old_versions": int(config.keep_old_versions),
            "startup_delay_minutes": int(config.startup_delay_minutes),
            "repeat_interval_hours": int(config.repeat_interval_hours),
            "size_warning_mb": int(config.size_warning_mb),
            "min_free_space_mb": int(config.min_free_space_mb),
            "use_hardlinks": bool(config.use_hardlinks),
            "global_exclude_patterns": list(config.global_exclude_patterns),
            "show_notifications": bool(config.show_notifications),
            "silent_when_unchanged": bool(config.silent_when_unchanged),
            "appearance_mode": config.appearance_mode,
            "language": config.language,
        },
        "ignored_scan_paths": [portabilize_path(p, roots_override) for p in config.ignored_scan_paths],
        "games": portable_games,
    }
    atomic_write_json(Path(dest_path), payload)
    return payload


def import_portable_profile(
    config: AppConfig,
    src_path: Path | str,
    *,
    merge: bool = True,
    import_settings: bool = False,
    roots_override: dict[str, Path] | None = None,
) -> tuple[int, int]:
    """Import a portable SaveGuard profile into `config`, adapting paths to the current PC.

    Returns `(added_games_count, added_ignored_paths_count)`.
    """
    from .backup_engine import paths_overlap

    raw_text = Path(src_path).read_text(encoding="utf-8")
    data = json.loads(raw_text)
    if not isinstance(data, dict) or ("games" not in data and "ignored_scan_paths" not in data):
        raise ValueError(t("err_invalid_profile"))

    if import_settings and isinstance(data.get("settings"), dict):
        s = data["settings"]
        config.keep_old_versions = max(0, int(s.get("keep_old_versions", config.keep_old_versions)))
        config.startup_delay_minutes = max(1, int(s.get("startup_delay_minutes", config.startup_delay_minutes)))
        config.repeat_interval_hours = max(0, int(s.get("repeat_interval_hours", config.repeat_interval_hours)))
        config.size_warning_mb = max(1, int(s.get("size_warning_mb", config.size_warning_mb)))
        config.min_free_space_mb = max(0, int(s.get("min_free_space_mb", config.min_free_space_mb)))
        config.use_hardlinks = bool(s.get("use_hardlinks", config.use_hardlinks))
        if isinstance(s.get("global_exclude_patterns"), list):
            config.global_exclude_patterns = [
                str(p).strip() for p in s["global_exclude_patterns"] if str(p).strip()
            ]
        config.show_notifications = bool(s.get("show_notifications", config.show_notifications))
        config.silent_when_unchanged = bool(s.get("silent_when_unchanged", config.silent_when_unchanged))

    if not merge:
        config.games.clear()
        config.ignored_scan_paths.clear()

    existing_source_norms: set[str] = {
        os.path.normcase(os.path.normpath(sp))
        for g in config.games
        for sp in g.source_paths
    }
    taken_safe_names: set[str] = {sanitize_folder_name(g.name).lower() for g in config.games}

    added_games = 0
    for raw_game in data.get("games") or []:
        if not isinstance(raw_game, dict):
            continue
        parsed = GameEntry.from_dict(raw_game)
        if not parsed.name or not parsed.source_paths:
            continue
        expanded_paths = [
            expand_portable_path(sp, roots_override)
            for sp in parsed.source_paths
            if sp.strip()
        ]
        # Filter out any path that overlaps a configured backup target
        safe_paths = [
            ep
            for ep in expanded_paths
            if not any(paths_overlap(ep, tgt) for tgt in config.backup_targets)
        ]
        if not safe_paths:
            continue
        if merge and all(os.path.normcase(os.path.normpath(ep)) in existing_source_norms for ep in safe_paths):
            continue

        final_name = parsed.name
        if sanitize_folder_name(final_name).lower() in taken_safe_names:
            for idx in range(2, 100):
                cand_name = f"{parsed.name} ({idx})"
                if sanitize_folder_name(cand_name).lower() not in taken_safe_names:
                    final_name = cand_name
                    break

        taken_safe_names.add(sanitize_folder_name(final_name).lower())
        for ep in safe_paths:
            existing_source_norms.add(os.path.normcase(os.path.normpath(ep)))

        config.games.append(
            GameEntry(
                id=uuid.uuid4().hex[:12] if any(g.id == parsed.id for g in config.games) else parsed.id,
                name=final_name,
                source_paths=safe_paths,
                enabled=parsed.enabled,
                exclude_patterns=parsed.exclude_patterns,
                notes=parsed.notes,
            )
        )
        added_games += 1

    existing_ignored_norms: set[str] = {
        os.path.normcase(os.path.normpath(p)) for p in config.ignored_scan_paths
    }
    added_ignored = 0
    for raw_ig in data.get("ignored_scan_paths") or []:
        if not isinstance(raw_ig, str) or not raw_ig.strip():
            continue
        expanded_ig = expand_portable_path(raw_ig, roots_override)
        norm_ig = os.path.normcase(os.path.normpath(expanded_ig))
        if norm_ig not in existing_ignored_norms:
            existing_ignored_norms.add(norm_ig)
            config.ignored_scan_paths.append(expanded_ig)
            added_ignored += 1

    return added_games, added_ignored

"""Deterministic content hashing, fast stat signatures, and exclusion filtering for game save folders."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import hashlib
import os
from pathlib import Path
import time
from typing import Sequence

from .config import win_long_path, win_walk_root
from .i18n import t


HASH_CHUNK_SIZE = 65536


@dataclass
class SnapshotFile:
    """A single file collected from a source path for hashing and copying."""

    source_index: int
    abs_path: Path
    rel_path: Path  # Relative inside the source root (or filename for single-file source)
    size: int
    mtime_ns: int = 0
    file_hash: str = ""


@dataclass
class SourceSnapshot:
    """Point-in-time inventory, stat fingerprint, and SHA-256 digest of a game's save path(s)."""

    existing_sources: list[Path]
    missing_sources: list[str]
    files: list[SnapshotFile]
    digest: str
    total_bytes: int
    stat_signature: str = ""

    @property
    def file_count(self) -> int:
        return len(self.files)


def should_exclude(rel_path: Path, patterns: Sequence[str]) -> bool:
    """Return True if a relative file or folder path matches any exclude glob pattern."""
    if not patterns:
        return False
    posix_lower = rel_path.as_posix().lower()
    parts_lower = [part.lower() for part in rel_path.parts]
    name_lower = rel_path.name.lower()

    for raw_pattern in patterns:
        pat = raw_pattern.strip().replace("\\", "/").lower()
        if not pat:
            continue
        if fnmatch.fnmatch(name_lower, pat) or fnmatch.fnmatch(posix_lower, pat):
            return True
        for part in parts_lower:
            if fnmatch.fnmatch(part, pat):
                return True
    return False


def _stream_file_into_hashers(
    abs_path: Path,
    aggregate_hasher: "hashlib._Hash | None" = None,
    *,
    retry_delay: float = 2.0,
) -> tuple["hashlib._Hash | None", str]:
    """Stream file bytes once into `aggregate_hasher` (cloned for retry safety) and per-file SHA-256."""
    long_p = win_long_path(abs_path)
    last_err: Exception | None = None
    for attempt in range(2):
        agg_next = aggregate_hasher.copy() if aggregate_hasher is not None else None
        file_hasher = hashlib.sha256()
        try:
            with open(long_p, "rb") as fh:
                while True:
                    chunk = fh.read(HASH_CHUNK_SIZE)
                    if not chunk:
                        break
                    file_hasher.update(chunk)
                    if agg_next is not None:
                        agg_next.update(chunk)
            return agg_next, file_hasher.hexdigest()
        except PermissionError as exc:
            last_err = exc
            if attempt == 0 and retry_delay > 0:
                time.sleep(retry_delay)
                continue
            raise PermissionError(t("err_file_locked", name=abs_path.name)) from exc
        except FileNotFoundError as exc:
            raise FileNotFoundError(t("err_file_vanished", name=abs_path.name)) from exc
    if last_err:
        raise last_err
    return aggregate_hasher, ""


def compute_file_sha256(abs_path: Path, *, retry_delay: float = 0.0) -> str:
    """Compute SHA-256 hex digest of a single file on disk."""
    _, file_digest = _stream_file_into_hashers(abs_path, None, retry_delay=retry_delay)
    return file_digest


def compute_snapshot_digest(snapshot: SourceSnapshot, *, retry_delay: float = 2.0) -> str:
    """Compute deterministic aggregate SHA-256 and per-file SHA-256 digests for `snapshot`."""
    hasher = hashlib.sha256()
    for sf in snapshot.files:
        header = f"{sf.source_index}|{sf.rel_path.as_posix().lower()}|{sf.size}\n".encode("utf-8")
        hasher.update(header)
        updated_hasher, file_digest = _stream_file_into_hashers(
            sf.abs_path,
            hasher,
            retry_delay=retry_delay,
        )
        assert updated_hasher is not None
        hasher = updated_hasher
        sf.file_hash = file_digest
        hasher.update(b"\n")
    snapshot.digest = hasher.hexdigest()
    return snapshot.digest


def _compute_stat_signature(missing_sources: Sequence[str], files: Sequence[SnapshotFile]) -> str:
    """Compute a fast metadata-only fingerprint over paths, file sizes, and nanosecond mtimes."""
    sig = hashlib.sha256()
    for ms in missing_sources:
        sig.update(f"MISS|{ms.lower()}\n".encode("utf-8"))
    for sf in files:
        sig.update(
            f"{sf.source_index}|{sf.rel_path.as_posix().lower()}|{sf.size}|{sf.mtime_ns}\n".encode("utf-8")
        )
    return sig.hexdigest()


def scan_sources(
    source_paths: Sequence[str],
    exclude_patterns: Sequence[str] = (),
    *,
    retry_delay: float = 2.0,
    compute_hash: bool = True,
) -> SourceSnapshot:
    """Walk all source paths, apply exclusions, build stat signature, and optionally compute SHA-256."""
    existing_sources: list[Path] = []
    missing_sources: list[str] = []
    files: list[SnapshotFile] = []
    total_bytes = 0

    for raw_src in source_paths:
        expanded = Path(os.path.expandvars(os.path.expanduser(raw_src)))
        if not expanded.exists():
            missing_sources.append(raw_src)
            continue

        src_idx = len(existing_sources)
        existing_sources.append(expanded)

        if expanded.is_file():
            rel = Path(expanded.name)
            if not should_exclude(rel, exclude_patterns):
                st = os.stat(win_long_path(expanded))
                files.append(SnapshotFile(src_idx, expanded, rel, st.st_size, st.st_mtime_ns))
                total_bytes += st.st_size
        elif expanded.is_dir():
            walk_root = win_walk_root(expanded)
            walk_root_path = Path(walk_root)
            for root, dirnames, filenames in os.walk(walk_root):
                root_path = Path(root)
                rel_root = root_path.relative_to(walk_root_path)

                kept_dirs = []
                for d in sorted(dirnames, key=str.lower):
                    rel_dir = rel_root / d if rel_root != Path(".") else Path(d)
                    if not should_exclude(rel_dir, exclude_patterns):
                        kept_dirs.append(d)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames, key=str.lower):
                    rel_file = rel_root / fname if rel_root != Path(".") else Path(fname)
                    if should_exclude(rel_file, exclude_patterns):
                        continue
                    abs_file = expanded / rel_file
                    try:
                        st = os.stat(win_long_path(root_path / fname))
                    except OSError:
                        continue
                    files.append(SnapshotFile(src_idx, abs_file, rel_file, st.st_size, st.st_mtime_ns))
                    total_bytes += st.st_size

    files.sort(key=lambda f: (f.source_index, f.rel_path.as_posix().lower()))
    stat_sig = _compute_stat_signature(missing_sources, files)

    snapshot = SourceSnapshot(
        existing_sources=existing_sources,
        missing_sources=missing_sources,
        files=files,
        digest="",
        total_bytes=total_bytes,
        stat_signature=stat_sig,
    )
    if compute_hash:
        compute_snapshot_digest(snapshot, retry_delay=retry_delay)
    return snapshot

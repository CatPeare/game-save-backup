"""Deterministic content hashing and exclusion filtering for game save folders."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import hashlib
import os
from pathlib import Path
import time
from typing import Sequence

from .config import win_long_path


HASH_CHUNK_SIZE = 65536


@dataclass
class SnapshotFile:
    """A single file collected from a source path for hashing and copying."""

    source_index: int
    abs_path: Path
    rel_path: Path  # Relative inside the source root (or filename for single-file source)
    size: int


@dataclass
class SourceSnapshot:
    """Point-in-time inventory and SHA-256 fingerprint of a game's save path(s)."""

    existing_sources: list[Path]
    missing_sources: list[str]
    files: list[SnapshotFile]
    digest: str
    total_bytes: int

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


def _hash_file_with_retry(
    abs_path: Path,
    hasher: "hashlib._Hash",
    *,
    retry_delay: float = 2.0,
) -> None:
    """Read and feed a file into `hasher`, retrying once if momentarily locked by a game."""
    long_p = win_long_path(abs_path)
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            with open(long_p, "rb") as fh:
                while True:
                    chunk = fh.read(HASH_CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
            return
        except PermissionError as exc:
            last_err = exc
            if attempt == 0 and retry_delay > 0:
                time.sleep(retry_delay)
                continue
            raise PermissionError(
                f"Dosya şu an başka bir program (oyun) tarafından kullanılıyor olabilir: {abs_path.name}"
            ) from exc
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Tarama sırasında dosya kayboldu veya taşındı: {abs_path.name}"
            ) from exc
    if last_err:
        raise last_err


def scan_sources(
    source_paths: Sequence[str],
    exclude_patterns: Sequence[str] = (),
    *,
    retry_delay: float = 2.0,
) -> SourceSnapshot:
    """Walk all source paths, apply exclusions, and compute a deterministic SHA-256 digest."""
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
                size = os.stat(win_long_path(expanded)).st_size
                files.append(SnapshotFile(src_idx, expanded, rel, size))
                total_bytes += size
        elif expanded.is_dir():
            for root, dirnames, filenames in os.walk(expanded):
                root_path = Path(root)
                rel_root = root_path.relative_to(expanded)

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
                    abs_file = root_path / fname
                    try:
                        st = os.stat(win_long_path(abs_file))
                    except OSError:
                        continue
                    files.append(SnapshotFile(src_idx, abs_file, rel_file, st.st_size))
                    total_bytes += st.st_size

    files.sort(key=lambda f: (f.source_index, f.rel_path.as_posix().lower()))

    hasher = hashlib.sha256()
    for sf in files:
        header = f"{sf.source_index}|{sf.rel_path.as_posix().lower()}|{sf.size}\n".encode("utf-8")
        hasher.update(header)
        _hash_file_with_retry(sf.abs_path, hasher, retry_delay=retry_delay)
        hasher.update(b"\n")

    return SourceSnapshot(
        existing_sources=existing_sources,
        missing_sources=missing_sources,
        files=files,
        digest=hasher.hexdigest(),
        total_bytes=total_bytes,
    )

"""Ensure `app/` is always on sys.path whether pytest is invoked from root or `app/`."""

from __future__ import annotations

from pathlib import Path
import sys

_APP_DIR = str(Path(__file__).resolve().parent.parent)
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)
